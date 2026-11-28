import asyncio
import json
import platform
import subprocess
import time
import os
import tempfile
import sys
import traceback

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
import select

import socket
from io import BytesIO
import PIL.Image
import PIL.ImageDraw
import PIL.ImageFont
import PIL.ImageChops
import re

from flask import Flask, request, jsonify
import threading
import logging
from datetime import datetime

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s', force=True)

# Seconds after sending a poem during which "no paper" means the poem was cut off
PRINT_WINDOW = 90
# Don't reprint a cut-off poem if paper only comes back after this many seconds
REPRINT_WINDOW = 30 * 60

# Module-level Flask app for Gunicorn
app = Flask(__name__)

# Global printer instance (initialized lazily)
_printer_instance = None
_ble_thread = None

def _load_printer_config():
    """Load printer name and MAC from the app config file."""
    config_path = os.path.join(os.path.dirname(__file__), "../../poetry_camera_config.json")
    for attempt in range(3):   # a writer may be replacing the file; try again before using defaults
        try:
            with open(os.path.abspath(config_path)) as f:
                cfg = json.load(f)
            cat_cfg = cfg.get("printer", {}).get("cat_printer", {})
            return cat_cfg.get("name", "MX06"), cat_cfg.get("mac_address", "")
        except Exception as e:
            logging.warning(f"Could not load printer config: {e}")
            time.sleep(0.3)
    logging.warning("Using default printer settings")
    return "MX06", ""


def _configured_printer():
    """(name, mac) of the Cat Printer chosen on the Settings tab, or None if the file can't be read right now.
    One quick read with no retries: the connection loop calls this every few seconds to notice a printer swap."""
    config_path = os.path.join(os.path.dirname(__file__), "../../poetry_camera_config.json")
    try:
        with open(os.path.abspath(config_path)) as f:
            cat_cfg = json.load(f).get("printer", {}).get("cat_printer", {})
        mac = cat_cfg.get("mac_address", "")
        return (cat_cfg.get("name", "MX06"), mac) if mac else None
    except Exception:
        return None


def get_printer():
    """Get or create the global printer instance."""
    global _printer_instance, _ble_thread
    if _printer_instance is None:
        logging.info("Initializing CatPrinter instance...")
        printer_name, printer_mac = _load_printer_config()
        logging.info(f"Printer config: name={printer_name} mac={printer_mac}")
        _printer_instance = CatPrinter(printer_name=printer_name, printer_mac=printer_mac, start_services=False)
        # Start BLE connection in a background thread
        _ble_thread = threading.Thread(target=_run_ble_loop, daemon=True)
        _ble_thread.start()
        logging.info("CatPrinter BLE thread started")
    return _printer_instance


def _run_ble_loop():
    """Run the BLE event loop in a background thread."""
    global _printer_instance
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_printer_instance.connect_and_send())
    except Exception as e:
        logging.error(f"BLE loop error: {e}")


# Module-level Flask routes for Gunicorn
@app.route("/", methods=['GET', 'POST'])
def http_server_upload():
    """Handle POST requests to receive text and add to the printer queue.
    Handle GET requests to provide the printer status and settings."""
    printer = get_printer()
    if request.method == 'POST':
        data = request.get_json()
        text = data.get("text") if data else None
        logging.info(f"Received print request: {text[:100] if text else 'None'}...")
        if text is not None:
            printer.text_queue.append(text)
            return "Sent to printer queue"
        else:
            return "Nothing :("
    else:
        return jsonify({
            "transmit": printer.transmit,
            "ready": printer.ready,
            "reprint_pending": printer.reprint_text is not None,
            "queued": len(printer.text_queue) + (1 if printer.image_queue else 0),   # prints waiting or under way
            "mac": printer.printer_mac,
            "address": printer.device.address if printer.device else None,
            "status": printer.status
        })


class CatPrinter:
    def __init__(self, printer_name='MX06', printer_mac='A7:09:08:1B:58:69', start_services=True):
        # Initialize the CatPrinter class with default printer name and MAC address.
        # Set up various properties for managing the printer connection and queues for images and text.
        self.printer_name = printer_name
        self.printer_mac = printer_mac
        self.device = None
        self.transmit = True
        self.ready = False
        self.awaiting_status = False
        self.status = {}
        self.image_queue = []
        self.text_queue = []
        # Paper-out recovery: remember the poem being printed so it can be reprinted
        self.last_text = None
        self.last_text_time = 0
        self.reprint_text = None
        
        # Only start services if requested (not when used as Gunicorn module)
        if start_services:
            self.app = Flask(__name__)
            # Setup Flask routes for handling HTTP requests.
            self.setup_routes()
            # Start Flask server in a new thread to handle incoming HTTP requests asynchronously.
            threading.Thread(target=self.start_flask_server).start()
            # Start the main async loop to handle BLE operations with the printer.
            asyncio.run(self.main())

    def setup_routes(self):
        # Define HTTP routes for the Flask application.
        @self.app.route("/", methods=['GET', 'POST'])
        def http_server_upload():
            # Handle POST requests to receive text and add to the printer queue.
            # Handle GET requests to provide the printer status and settings.
            if request.method == 'POST':
                text = request.get_json().get("text")
                print(text)
                if text is not None:
                    # Get the current date
                    current_date = datetime.now().strftime("%B %d, %Y")
                    # Create the footer text
                    footer_text = f"\n\nWritten by The Poeteer, {current_date}"
                    # Append the footer text to the main text
                    full_text = text + footer_text

                    # Log the full text for verification
                    logging.info(f"Full text with footer: {full_text}")

                    self.text_queue.append(text)
                    return "Sent to printer queue"
                else:
                    return "Nothing :("
            else:
                return jsonify({
                    "transmit": self.transmit,
                    "ready": self.ready,
                    "address": self.device.address if self.device else None,
                    "status": self.status
                })

    def start_flask_server(self):
        # Start the Flask server on port 5002 without using the reloader.
        self.app.run(port=5002, use_reloader=False)

    def crc8(self, data):
        crc = 0
        crc8_table = [
            0x00, 0x07, 0x0e, 0x09, 0x1c, 0x1b, 0x12, 0x15, 0x38, 0x3f, 0x36, 0x31,
            0x24, 0x23, 0x2a, 0x2d, 0x70, 0x77, 0x7e, 0x79, 0x6c, 0x6b, 0x62, 0x65,
            0x48, 0x4f, 0x46, 0x41, 0x54, 0x53, 0x5a, 0x5d, 0xe0, 0xe7, 0xee, 0xe9,
            0xfc, 0xfb, 0xf2, 0xf5, 0xd8, 0xdf, 0xd6, 0xd1, 0xc4, 0xc3, 0xca, 0xcd,
            0x90, 0x97, 0x9e, 0x99, 0x8c, 0x8b, 0x82, 0x85, 0xa8, 0xaf, 0xa6, 0xa1,
            0xb4, 0xb3, 0xba, 0xbd, 0xc7, 0xc0, 0xc9, 0xce, 0xdb, 0xdc, 0xd5, 0xd2,
            0xff, 0xf8, 0xf1, 0xf6, 0xe3, 0xe4, 0xed, 0xea, 0xb7, 0xb0, 0xb9, 0xbe,
            0xab, 0xac, 0xa5, 0xa2, 0x8f, 0x88, 0x81, 0x86, 0x93, 0x94, 0x9d, 0x9a,
            0x27, 0x20, 0x29, 0x2e, 0x3b, 0x3c, 0x35, 0x32, 0x1f, 0x18, 0x11, 0x16,
            0x03, 0x04, 0x0d, 0x0a, 0x57, 0x50, 0x59, 0x5e, 0x4b, 0x4c, 0x45, 0x42,
            0x6f, 0x68, 0x61, 0x66, 0x73, 0x74, 0x7d, 0x7a, 0x89, 0x8e, 0x87, 0x80,
            0x95, 0x92, 0x9b, 0x9c, 0xb1, 0xb6, 0xbf, 0xb8, 0xad, 0xaa, 0xa3, 0xa4,
            0xf9, 0xfe, 0xf7, 0xf0, 0xe5, 0xe2, 0xeb, 0xec, 0xc1, 0xc6, 0xcf, 0xc8,
            0xdd, 0xda, 0xd3, 0xd4, 0x69, 0x6e, 0x67, 0x60, 0x75, 0x72, 0x7b, 0x7c,
            0x51, 0x56, 0x5f, 0x58, 0x4d, 0x4a, 0x43, 0x44, 0x19, 0x1e, 0x17, 0x10,
            0x05, 0x02, 0x0b, 0x0c, 0x21, 0x26, 0x2f, 0x28, 0x3d, 0x3a, 0x33, 0x34,
            0x4e, 0x49, 0x40, 0x47, 0x52, 0x55, 0x5c, 0x5b, 0x76, 0x71, 0x78, 0x7f,
            0x6a, 0x6d, 0x64, 0x63, 0x3e, 0x39, 0x30, 0x37, 0x22, 0x25, 0x2c, 0x2b,
            0x06, 0x01, 0x08, 0x0f, 0x1a, 0x1d, 0x14, 0x13, 0xae, 0xa9, 0xa0, 0xa7,
            0xb2, 0xb5, 0xbc, 0xbb, 0x96, 0x91, 0x98, 0x9f, 0x8a, 0x8d, 0x84, 0x83,
            0xde, 0xd9, 0xd0, 0xd7, 0xc2, 0xc5, 0xcc, 0xcb, 0xe6, 0xe1, 0xe8, 0xef,
            0xfa, 0xfd, 0xf4, 0xf3
        ]
        if len(crc8_table) != 256:
            raise ValueError("CRC8 table must contain 256 values.")
        for byte in data:
            crc = crc8_table[(crc ^ byte) & 0xFF]
        return crc & 0xFF

    def formatMessage(self, command, data):
        # Format a message to send to the printer, including the command, data, and CRC8 checksum.
        data = [0x51, 0x78] + [command] + [0x00] + [len(data)] + [0x00] + data + [self.crc8(data)] + [0xFF]
        return bytes(data)

    def printer_swapped(self):
        """True (and switch to it) if a different Cat Printer was chosen on the Settings tab."""
        chosen = _configured_printer()
        if not chosen or chosen[1].upper() == (self.printer_mac or "").upper():
            return False
        logging.info(f"Printer swapped on the Settings tab: {self.printer_name} {self.printer_mac} -> {chosen[0]} {chosen[1]}")
        self.printer_name, self.printer_mac = chosen
        self.device = None
        self.ready = False
        return True

    async def connect_and_send(self):
        retry_count = 0  # Initialize retry_count
        
        # Continuously try to connect to the printer and send queued images and text.
        while True:
            # FIX: Mandatory cool-down to prevent BlueZ "In Progress" loops
            await asyncio.sleep(2)
            
            if self.printer_swapped():
                retry_count = 0
            try:
                logging.info("Attempting to connect to the printer")
                # Connect directly via pre-computed BlueZ dbus path to avoid any
                # StartDiscovery call, which conflicts with the propmanager GATT
                # peripheral server running on the same adapter.
                if self.printer_mac:
                    dbus_path = "/org/bluez/hci0/dev_" + self.printer_mac.replace(":", "_")
                    client_target = BLEDevice(
                        address=self.printer_mac,
                        name=self.printer_name,
                        details={"path": dbus_path},
                        rssi=-70,
                    )
                    logging.info(f"Connecting directly to printer MAC {self.printer_mac} via {dbus_path}")
                else:
                    scanner = BleakScanner(detection_callback=self.detect_printer)
                    await scanner.start()
                    for _ in range(50):
                        await asyncio.sleep(0.1)
                        if self.device:
                            break
                    try:
                        await scanner.stop()
                    except Exception as stop_e:
                        logging.warning(f"Scanner stop ignored: {stop_e}")
                    if not self.device:
                        raise BleakError(f"No device named {self.printer_name} or MAC {self.printer_mac} could be found.")
                    client_target = self.device

                disconnected_event = asyncio.Event()

                def on_disconnect(c):
                    self.ready = False
                    logging.info("Printer BLE disconnected - will reconnect")
                    disconnected_event.set()

                async with BleakClient(client_target, disconnected_callback=on_disconnect) as client:
                    disconnected_event.clear()
                    self.transmit = True
                    self.awaiting_status = False   # a fresh connection asks for the printer's status again
                    await client.start_notify(self.NotifyCharacteristic, self.notification_handler)
                    logging.info("Printer ready")
                    
                    # FIX: Reset retry count on successful connection
                    retry_count = 0 
                    
                    last_swap_check = time.time()
                    while not disconnected_event.is_set():
                        # A different printer chosen on the Settings tab: drop this one (between prints) and connect to it
                        if not self.image_queue and time.time() - last_swap_check > 3:
                            last_swap_check = time.time()
                            if self.printer_swapped():
                                retry_count = 0
                                break
                        while not self.ready and not self.awaiting_status:
                            logging.debug("Awaiting printer status")
                            self.awaiting_status = True
                            await client.write_gatt_char(self.PrinterCharacteristic, self.formatMessage(self.GetDevState, [0x00]) + self.formatMessage(self.ControlLattice, self.FinishLattice))
                            await asyncio.sleep(0.5)
                        
                        # Paper reloaded after a cut-off print: reprint the whole poem once
                        if (self.reprint_text and self.ready and not self.status.get("no_paper")):
                            if time.time() - self.last_text_time < REPRINT_WINDOW:
                                logging.info("Paper back - reprinting the poem that was cut off")
                                self.text_queue.insert(0, self.reprint_text)
                            else:
                                logging.info("Paper back, but cut-off poem is too old - not reprinting")
                            self.reprint_text = None

                        if self.text_queue:
                            text = self.text_queue.pop(0)
                            self.last_text = text
                            self.last_text_time = time.time()
                            if text:
                                text, lucky = self.split_lucky(text)
                                self.image_queue.append(self.drawTestPattern(None, -80))
                                # Each image comes out of the printer upside-down-first, so whatever is sent
                                # first ends up lowest on the strip: the lucky-number block goes before the poem.
                                if lucky:
                                    self.image_queue.append(self.drawTestPattern(self.create_lucky_block(lucky), 0, 17000))
                                self.image_queue.append(self.drawTestPattern(self.create_text(text), 0, 17000))
                                self.image_queue.append(self.drawTestPattern(None, 100))

                        if self.image_queue:
                            data = self.image_queue.pop(0)
                            # Diagnostics (a few log lines per poem): how much was sent, how long it took,
                            # and how long the printer held us off with XOff.
                            sent_t0, sent_total, stalled = time.time(), len(data), 0.0
                            while data:
                                await client.write_gatt_char(self.PrinterCharacteristic, bytes(data[:self.PacketLength]))
                                data = data[self.PacketLength:]
                                stall_t0 = time.time()
                                while not self.transmit and data and not disconnected_event.is_set():
                                    await asyncio.sleep(0.01)
                                stalled += time.time() - stall_t0 if time.time() - stall_t0 > 0.05 else 0
                                await asyncio.sleep(0.01)
                            await asyncio.sleep(0.05)
                            logging.info("Print data sent: %d bytes in %.1fs (printer paused us %.1fs)%s",
                                         sent_total, time.time() - sent_t0, stalled,
                                         "" if self.transmit else " - printer still holding off")
                        else:
                            logging.debug("Idle state - no data to print")
                            try:
                                await asyncio.wait_for(disconnected_event.wait(), timeout=1.0)
                            except asyncio.TimeoutError:
                                pass

            except Exception as e:
                self.ready = False
                err_str = str(e)
                logging.error(f"Exception in connect_and_send: {e}")
                traceback.print_exc(file=sys.stdout)

                if "InProgress" in err_str:
                    # BlueZ adapter is temporarily busy (e.g. propmanager GATT server
                    # initialising). Disconnect any stale connection and retry quickly
                    # with a fixed short wait — don't grow the backoff counter.
                    logging.info("BlueZ busy (InProgress) — disconnecting stale connection and retrying in 5 s...")
                    try:
                        await asyncio.get_event_loop().run_in_executor(
                            None,
                            lambda: subprocess.run(
                                ["bluetoothctl", "disconnect", self.printer_mac],
                                capture_output=True, timeout=5
                            )
                        )
                    except Exception:
                                pass
                    await asyncio.sleep(5)
                else:
                    retry_count += 1
                    wait_time = min(5 * retry_count, 60)
                    logging.info(f"Retrying connection in {wait_time} seconds (Attempt {retry_count})...")
                    for _ in range(wait_time):           # a printer swap on the Settings tab cuts the wait short
                        await asyncio.sleep(1)
                        if _configured_printer() and _configured_printer()[1].upper() != (self.printer_mac or "").upper():
                            break

    def drawTestPattern(self, image_data, feed_amount=0, energy=0x2EE0):
        # Prepare a test pattern or image data for printing, including paper feed commands.
        cmdqueue = []
        cmdqueue += self.formatMessage(self.GetDevState, [0x00])
        cmdqueue += self.formatMessage(self.SetQuality, [0x33])
        cmdqueue += self.formatMessage(self.ControlLattice, self.PrintLattice)
        cmdqueue += self.formatMessage(self.SetEnergy, [energy.to_bytes(2, 'little')[0], energy.to_bytes(2, 'little')[1]])
        cmdqueue += self.formatMessage(self.DrawingMode, [0])
        cmdqueue += self.formatMessage(self.OtherFeedPaper, self.ImgPrintSpeed)
        if image_data:
            if type(image_data) != PIL.Image.Image:
                image_data = BytesIO(image_data)
                image = PIL.Image.open(image_data)
                try:
                    new_image = PIL.Image.new("RGBA", image.size, "WHITE")
                    new_image.paste(image, (0, 0), image)
                    image = new_image
                except:
                    pass
            else:
                image = image_data
            if image.width > self.PrinterWidth:
                height = int(image.height * (self.PrinterWidth / image.width))
                image = image.resize((self.PrinterWidth, height))
            image = image.convert("1")
            if image.width < self.PrinterWidth:
                padded_image = PIL.Image.new("1", (self.PrinterWidth, image.height), 1)
                padded_image.paste(image)
                image = padded_image
            image = image.rotate(180)
            for y in range(0, image.height):
                bmp = []
                bit = 0
                for x in range(0, image.width):
                    if bit % 8 == 0:
                        bmp += [0x00]
                    bmp[int(bit / 8)] >>= 1
                    if not image.getpixel((x, y)):
                        bmp[int(bit / 8)] |= 0x80
                    else:
                        bmp[int(bit / 8)] |= 0
                    bit += 1
                cmdqueue += self.formatMessage(self.DrawBitmap, bmp)
        cmdqueue += self.formatMessage(self.OtherFeedPaper, self.BlankSpeed)
        if feed_amount > 0:
            cmdqueue += self.formatMessage(self.FeedPaper, [feed_amount.to_bytes(2, 'little')[0], feed_amount.to_bytes(2, 'little')[1]])
        else:
            feed_amount = abs(feed_amount)
            cmdqueue += self.formatMessage(self.RetractPaper, [feed_amount.to_bytes(2, 'little')[0], feed_amount.to_bytes(2, 'little')[1]])
        return cmdqueue

    def create_text(self, text, font_name="/home/shschubert/PoetryCamera/fonts/MarckScript-Regular.ttf", font_size=40):
        # Create an image from text using specified font settings.
        img = PIL.Image.new('RGB', (self.PrinterWidth, 5000), color=(255, 255, 255))
        font = PIL.ImageFont.truetype(font_name, font_size)
        d = PIL.ImageDraw.Draw(img)
        lines = []
        for line in text.splitlines():
            lines.append(self.get_wrapped_text(line, font, self.PrinterWidth))
        lines = "\n".join(lines)
        d.text((0, 0), lines, fill=(0, 0, 0), font=font)
        return self.trim(img)

    def split_lucky(self, text):
        # A trailing "\x1fLUCKY:NN" marker (added by main.py) asks for the lucky-number block.
        if "\x1fLUCKY:" in text:
            text, _, num = text.partition("\x1fLUCKY:")
            num = num.strip()
            if num.isdigit():
                return text.rstrip(), num
            return text.rstrip(), None
        return text, None

    def create_lucky_block(self, number, font_name="/home/shschubert/PoetryCamera/fonts/MarckScript-Regular.ttf"):
        # Small instruction line, then the number large and bold, with a gap above.
        def block(text, size, stroke):
            font = PIL.ImageFont.truetype(font_name, size)
            img = PIL.Image.new('RGB', (self.PrinterWidth, 600), color=(255, 255, 255))
            d = PIL.ImageDraw.Draw(img)
            d.text((0, 0), "\n".join(self.get_wrapped_text(l, font, self.PrinterWidth - 2 * stroke) for l in text.splitlines()),
                   fill=(0, 0, 0), font=font, stroke_width=stroke, stroke_fill=(0, 0, 0))
            return self.trim(img)
        parts = [block("Tell Zoltar your lucky number to hear your poem.", 40, 1),
                 block("Your lucky number is", 40, 1),
                 block(str(number), 130, 3)]
        height = 30 + 24 + sum(p.height + 14 for p in parts if p)
        out = PIL.Image.new('RGB', (self.PrinterWidth, height), color=(255, 255, 255))
        y = 30
        for p in parts:
            if p:
                out.paste(p, (max((self.PrinterWidth - p.width) // 2, 0), y))
                y += p.height + 14
        return out

    def get_wrapped_text(self, text: str, font: PIL.ImageFont.ImageFont, line_length: int):
        # Wrap text to fit within the specified line length, considering the font size.
        if font.getlength(text) <= line_length:
            return text
        lines = ['']
        for word in text.split():
            line = f'{lines[-1]} {word}'.strip()
            if font.getlength(line) <= line_length:
                lines[-1] = line
            else:
                lines.append(word)
        return '\n'.join(lines)

    def trim(self, im):
        # Trim the image to remove any excess white space around the text.
        bg = PIL.Image.new(im.mode, im.size, (255, 255, 255))
        diff = PIL.ImageChops.difference(im, bg)
        diff = PIL.ImageChops.add(diff, diff, 2.0)
        bbox = diff.getbbox()
        if bbox:
            return im.crop((bbox[0], bbox[1], bbox[2], bbox[3] + 10))

    async def main(self):
        # Main asynchronous function to handle server and printer operations concurrently.
        await asyncio.gather(
            self.run_server(),
            self.connect_and_send(),
            self.get_status()
        )

    async def run_server(self):
        # Run a TCP server to handle incoming print jobs.
        print("server starting")
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(('localhost', 9101))
        server.listen(8)
        server.setblocking(False)

        print("server ready")
        while True:
            client, _ = await asyncio.get_event_loop().sock_accept(server)
            asyncio.create_task(self.handle_client(client))

    async def handle_client(self, client):
        # Handle incoming connections and process print jobs.
        print("client connected")
        client.settimeout(2)
        ps = b''
        while True:
            try:
                ready_to_read, ready_to_write, in_error = \
                    select.select([client, ], [client, ], [], 5)
            except select.error:
                client.shutdown(2)
                client.close
                print('connection closed')
                break
            new_data = await asyncio.get_event_loop().sock_recv(client, 1024)
            if b"%!PS" in new_data:
                new_data = b"%!PS" + new_data.split(b"%!PS")[-1]
            ps += new_data
            if new_data:
                print("received some bytes on the socket")
            else:
                client.shutdown(2)
                client.close()
                print('empty receive')
                break
        if b"%%BoundingBox" not in ps:
            ps = ps.replace(b"\n", b"\n%%BoundingBox: 0 0 595 842\n", 1)
        ps = re.sub(b"\x1b.*?\x0a", b"", ps)
        ps = re.sub(b"@PJL.*?\x0a", b"", ps)
        ps = re.sub(b"\x1b.*?$", b"", ps)
        print("adding job to queue")
        self.image_queue.append(self.drawTestPattern(ps))

    async def get_status(self):
        # Periodically check the printer status and update the status queue.
        while True:
            await asyncio.sleep(5)
            print("getting status")
            self.image_queue.append(self.formatMessage(self.GetDevState, [0x00]) + self.formatMessage(self.ControlLattice, self.FinishLattice))

    def detect_printer(self, detected, advertisement_data):
        # Detect printers based on the specified name or MAC address.
        if detected.name == self.printer_name or detected.address == self.printer_mac:
            self.device = detected

    def notification_handler(self, sender, data):
        # Handle notifications from the printer, updating the transmit status and printer status.
        # Status is polled about once a second, so only log when something changes
        if tuple(data) == self.XOff:
            self.transmit = False
            return
        if tuple(data) == self.XOn:
            self.transmit = True
            return
        if data[2] == self.GetDevState:
            self.awaiting_status = False
            if data[6] != getattr(self, "_last_status_byte", None):
                logging.info("Printer status byte: {:08b}".format(data[6]))
                self._last_status_byte = data[6]
            self.status = {
                "no_paper": True if data[6] & 0b00000001 else False,
                "cover_open": True if data[6] & 0b00000010 else False,
                "over_temp": True if data[6] & 0b00000100 else False,
                "battery_low": True if data[6] & 0b00001000 else False,
            }
            self.ready = (data[6] & 0b00001111) == 0b00000000
            # Out of paper shortly after a poem was sent: it was probably cut off
            if (self.status["no_paper"] and self.last_text and self.reprint_text is None
                    and time.time() - self.last_text_time < PRINT_WINDOW):
                logging.warning("Printer out of paper during a print - will reprint when paper is back")
                self.reprint_text = self.last_text

    # Commands
    RetractPaper = 0xA0
    FeedPaper = 0xA1
    DrawBitmap = 0xA2
    GetDevState = 0xA3
    ControlLattice = 0xA6
    GetDevInfo = 0xA8
    OtherFeedPaper = 0xBD
    DrawingMode = 0xBE
    SetEnergy = 0xAF
    SetQuality = 0xA4

    PrintLattice = [0xAA, 0x55, 0x17, 0x38, 0x44, 0x5F, 0x5F, 0x5F, 0x44, 0x38, 0x2C]
    FinishLattice = [0xAA, 0x55, 0x17, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x17]
    XOff = (0x51, 0x78, 0xAE, 0x01, 0x01, 0x00, 0x10, 0x70, 0xFF)
    XOn = (0x51, 0x78, 0xAE, 0x01, 0x01, 0x00, 0x00, 0x00, 0xFF)

    PrinterWidth = 384
    ImgPrintSpeed = [0x19]
    BlankSpeed = [0x05]

    PacketLength = 100
    PrinterCharacteristic = "0000AE01-0000-1000-8000-00805F9B34FB"
    NotifyCharacteristic = "0000AE02-0000-1000-8000-00805F9B34FB"

if __name__ == "__main__":
    printer = CatPrinter()
    asyncio.run(printer.main())