"""
Poetry Camera Web Interface

Flask application providing web-based configuration and management.
"""

import os
import sys
import requests
from datetime import datetime
from flask import (
    Flask, render_template, request, redirect, url_for, 
    flash, jsonify
)

from .wifi_manager import wifi_manager
from .system_manager import system_manager
from .config_manager import config_manager
from .poem_stats import backfill_events, canned_streak, EVENTS_DIR
from .health_monitor import NETGUARD_STATE_DIR

# Shared UI kit (https://github.com/schubbydoo/propkit), cloned to ~/propkit on the Pi
sys.path.insert(0, os.path.expanduser("~/propkit"))
import propkit
from propkit import flask_app as propkit_flask
from propkit.stats import StatsSpec
from . import ai_health, ai_settings
from .capabilities import capabilities

# Create Flask app
app = Flask(__name__)
app.secret_key = config_manager.get_secret_key()


# ==================== Authentication ====================

ACTIVE_TAB = {'settings': 'settings'}


@app.context_processor
def inject_globals():
    """Inject global variables into all templates."""
    return {
        'version': system_manager.get_version(),
        'current_year': datetime.now().year,
        'is_in_ap_mode': wifi_manager.is_ap_mode(),
        'active_page': ACTIVE_TAB.get(request.endpoint),
    }


# ==================== Page Routes ====================

@app.route('/settings')
def settings():
    """Settings page for the printer and Zoltar (the AI settings live on propkit's AI tab)."""
    printer_config = config_manager.get_printer_config()
    return render_template('settings.html', printer_config=printer_config)


# ==================== API Routes - Status ====================

@app.route('/api/status')
def api_status():
    """Get overall device status."""
    wifi_status = wifi_manager.get_current_connection()
    system_info = system_manager.get_system_info()
    
    # Try to get printer status
    printer_status = {"connected": False}
    try:
        response = requests.get("http://127.0.0.1:5002", timeout=2)
        if response.ok:
            printer_status = response.json()
    except:
        pass
    
    return jsonify({
        "success": True,
        "wifi": wifi_status,
        "system": system_info,
        "printer": printer_status
    })


# ==================== API Routes - Settings ====================

@app.route('/api/settings/printer', methods=['GET', 'POST'])
def api_settings_printer():
    """Get or update printer settings."""
    if request.method == 'GET':
        config = config_manager.get_printer_config()
        return jsonify({
            "success": True,
            "config": config
        })
    
    # POST - update settings
    data = request.get_json()
    if not data:
        return jsonify({"success": False, "error": "No data provided"}), 400
    
    result = config_manager.update_printer_config(data)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@app.route('/api/settings/zoltar', methods=['GET', 'POST'])
def api_settings_zoltar():
    """Lucky-number feature: switch, Zoltar's address and shared token (the token is never sent back)."""
    import zoltar_poems
    if request.method == 'POST':
        data = request.get_json() or {}
        try:
            zoltar_poems.save_settings(data)
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 400
    s = zoltar_poems.get_settings()
    return jsonify({"success": True, "config": {"enabled": s["enabled"], "address": s["address"],
                                                 "token_set": bool(s["token"])},
                    "last_send": zoltar_poems.last_send()})


@app.route('/api/settings/zoltar/test', methods=['POST'])
def api_settings_zoltar_test():
    """Check the saved Zoltar address and token without sending a poem or using a lucky number."""
    import zoltar_poems
    return jsonify({"success": True, "result": zoltar_poems.check()})


@app.route('/api/printer/test', methods=['POST'])
def api_printer_test():
    """Send a test print to the printer, only if it is connected and idle.
    (Poems are queued while the printer is away so none are lost; a test print is not, or presses pile up.)"""
    try:
        try:
            st = requests.get("http://127.0.0.1:5002", timeout=3).json()
        except requests.exceptions.RequestException:
            return jsonify({"success": False, "error": "Could not connect to printer service"}), 503
        mac = (st.get("mac") or "").upper()
        who = next(("%s (%s)" % (p["label"], p["name"]) for p in config_manager.get_cat_printers()
                    if p["mac_address"].upper() == mac), "The printer")
        status = st.get("status") or {}
        if not st.get("ready"):
            return jsonify({"success": False, "error": "%s is not connected. Is it switched on and nearby? "
                                                       "Nothing was printed." % who}), 409
        if status.get("no_paper"):
            return jsonify({"success": False, "error": "%s is out of paper. Nothing was printed." % who}), 409
        if st.get("queued"):
            return jsonify({"success": False, "error": "%s is busy printing. Try again when it stops." % who}), 409
        test_text = "Poetry Camera Test Print\n\nIf you can read this, your printer is working correctly!"
        response = requests.post(
            "http://127.0.0.1:5002",
            json={"text": test_text},
            timeout=10
        )
        if response.ok:
            return jsonify({
                "success": True,
                "message": "Test print sent to %s" % (who if who != "The printer" else "the printer")
            })
        else:
            return jsonify({
                "success": False,
                "error": "Printer did not respond"
            }), 500
    except requests.exceptions.ConnectionError:
        return jsonify({
            "success": False,
            "error": "Could not connect to printer service"
        }), 500
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


# ==================== Shared System tab (propkit) ====================

def _printer_rows():
    """Extra System-tab row: what the printer service reports."""
    try:
        d = requests.get("http://127.0.0.1:5002", timeout=1).json()
        st = d.get("status") or {}
        if st.get("no_paper"):
            return [{"k": "Printer", "v": "Out of paper", "color": "bad"}]
        if st.get("cover_open") or st.get("over_temp"):
            return [{"k": "Printer", "v": "Cover open or too hot", "color": "warn"}]
        return [{"k": "Printer", "v": "Ready" if d.get("ready") else "Connecting", "color": "good" if d.get("ready") else "warn"}]
    except Exception:
        return [{"k": "Printer", "v": "Printer service not responding", "color": "bad"}]


def _banner():
    """Page-wide warning when the last poems were canned backups (the AI could not be reached)."""
    n = canned_streak()
    if n >= 2:
        return {"tone": "warn", "href": "/ai",
                "text": f"The last {n} poems were generic backup poems: the camera can't reach the AI service. Check the network and the AI keys."}
    return None


BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
PROP_CONFIG = propkit.PropConfig(
    name="Poetry Camera", brand=("POETRY", "CAMERA"),
    tabs=[("dashboard", "/", "Dashboard"), ("settings", "/settings", "Settings"),
          ("ai", "/ai", "AI"), ("system", "/system", "System")],
    service_name="poetrycamera.service", base_dir=BASE_DIR,
    state_dir=os.path.abspath(NETGUARD_STATE_DIR),
    hotspot_profile="PoetCam",
    login=True, login_username=config_manager.get_username(),   # shared login for the whole app (set at /setup)
    allow_repo_change=True,   # the shared login guards every page once a password is set
    extra_health=_printer_rows, banner=_banner,
    capabilities=capabilities, app_version=system_manager.get_version(),
    stats=StatsSpec(noun="poem", outcomes={"ok": ("Written", "good"), "fallback": ("Canned poem (AI failed)", "warn")}, show_text=False),
    events_dir=EVENTS_DIR, dashboard_path="/",
    ai=ai_settings.build(),   # the shared AI tab (keys, model, prompt, demo context, test)
)
propkit_flask.install(app, PROP_CONFIG)
backfill_events()   # one-time copy of the old poem log into the shared activity events (safe to repeat)
ai_health.start_background()   # key and model check at start-up and once a day


# ==================== Error Handlers ====================

@app.errorhandler(404)
def not_found(e):
    """Handle 404 errors."""
    if request.path.startswith('/api/'):
        return jsonify({"success": False, "error": "Not found"}), 404
    return render_template('404.html'), 404


@app.errorhandler(500)
def server_error(e):
    """Handle 500 errors."""
    if request.path.startswith('/api/'):
        return jsonify({"success": False, "error": "Internal server error"}), 500
    flash('An unexpected error occurred.', 'danger')
    return redirect('/')


# ==================== Main ====================

def create_app():
    """Application factory."""
    return app


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8000, debug=True)
