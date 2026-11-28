/**
 * Poetry Camera - Settings JavaScript
 */

document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('btn-save-printer').addEventListener('click', savePrinterSettings);
    document.getElementById('btn-test-print').addEventListener('click', testPrint);
    document.getElementById('btn-save-zoltar').addEventListener('click', saveZoltarSettings);
    document.getElementById('btn-test-zoltar').addEventListener('click', testZoltar);
    loadZoltarSettings();

    initCatPrinters();

    // Printer type change handler
    document.getElementById('printer-type').addEventListener('change', updatePrinterVisibility);

    // Initialize printer visibility
    updatePrinterVisibility();
});

// ==================== Printer Visibility ====================

function updatePrinterVisibility() {
    const printerType = document.getElementById('printer-type').value;
    const catSettings = document.getElementById('cat-printer-settings');
    const networkSettings = document.getElementById('network-printer-settings');

    if (printerType === 'cat_printer') {
        catSettings.style.display = 'block';
        networkSettings.style.display = 'none';
    } else if (printerType === 'network_printer') {
        catSettings.style.display = 'none';
        networkSettings.style.display = 'block';
    } else {
        // Both
        catSettings.style.display = 'block';
        networkSettings.style.display = 'block';
    }
}

// ==================== Cat Printers (saved list, one in use) ====================

let catPrinters = [];
let catSelected = 0;
let catActiveMac = '';

function initCatPrinters() {
    try {
        const data = JSON.parse(document.getElementById('cat-printers-data').textContent);
        catPrinters = data.printers || [];
        catActiveMac = (data.active || '').toUpperCase();
    } catch (e) { catPrinters = []; }
    if (!catPrinters.length) catPrinters = [{label: 'Original', name: 'MX06', mac_address: ''}];
    catSelected = Math.max(0, catPrinters.findIndex(p => (p.mac_address || '').toUpperCase() === catActiveMac));

    document.getElementById('cat-printer-select').addEventListener('change', e => {
        catSelected = parseInt(e.target.value);
        renderCatPrinters();
    });
    for (const [id, key] of [['cat-printer-label', 'label'], ['cat-printer-name', 'name'], ['cat-printer-mac', 'mac_address']]) {
        document.getElementById(id).addEventListener('input', e => {
            catPrinters[catSelected][key] = e.target.value;
            renderCatOptions();
        });
    }
    document.getElementById('btn-cat-add').addEventListener('click', () => {
        catPrinters.push({label: 'Spare', name: 'MX06', mac_address: ''});
        catSelected = catPrinters.length - 1;
        renderCatPrinters();
        document.getElementById('cat-printer-mac').focus();
    });
    document.getElementById('btn-cat-remove').addEventListener('click', () => {
        if (catPrinters.length < 2) {
            showNotification('Keep at least one Cat Printer', 'warning');
            return;
        }
        catPrinters.splice(catSelected, 1);
        catSelected = Math.max(0, catPrinters.findIndex(p => (p.mac_address || '').toUpperCase() === catActiveMac));
        renderCatPrinters();
    });
    renderCatPrinters();
}

function catOptionText(p) {
    const mac = (p.mac_address || '').toUpperCase();
    const tail = mac ? ' (…' + mac.slice(-5) + ')' : ' (no MAC yet)';
    return (p.label || 'Printer') + ' — ' + (p.name || 'MX06') + tail + (mac && mac === catActiveMac ? ' · in use' : '');
}

function renderCatOptions() {
    const sel = document.getElementById('cat-printer-select');
    sel.innerHTML = '';
    catPrinters.forEach((p, i) => {
        const o = document.createElement('option');
        o.value = i;
        o.textContent = catOptionText(p);
        sel.appendChild(o);
    });
    sel.value = catSelected;
}

function renderCatPrinters() {
    renderCatOptions();
    const p = catPrinters[catSelected];
    document.getElementById('cat-printer-label').value = p.label || '';
    document.getElementById('cat-printer-name').value = p.name || '';
    document.getElementById('cat-printer-mac').value = p.mac_address || '';
}

// ==================== Save Printer Settings ====================

async function savePrinterSettings() {
    const btn = document.getElementById('btn-save-printer');

    const config = {
        type: document.getElementById('printer-type').value,
        cat_printers: catPrinters,
        cat_printer_selected: catSelected,
        network_printer: {
            address: document.getElementById('network-printer-address').value,
            port: parseInt(document.getElementById('network-printer-port').value) || 9100
        }
    };

    setButtonLoading(btn, true);

    try {
        const result = await apiCall('/api/settings/printer', 'POST', config);

        if (result.success) {
            catActiveMac = (catPrinters[catSelected].mac_address || '').toUpperCase();
            renderCatPrinters();
            showNotification('Printer settings saved!', 'success');
        } else {
            showNotification(result.error || 'Failed to save settings', 'danger');
        }
    } catch (error) {
        showNotification('Error saving settings: ' + error.message, 'danger');
    } finally {
        setButtonLoading(btn, false);
    }
}

// ==================== Test Print ====================

async function testPrint() {
    const btn = document.getElementById('btn-test-print');
    setButtonLoading(btn, true);
    try {
        const result = await apiCall('/api/printer/test', 'POST');
        if (result.success) {
            showNotification((result.message || 'Test print sent') + '!', 'success');
        } else {
            showNotification(result.error || 'Failed to send test print', 'danger');
        }
    } catch (error) {
        showNotification(error.message, 'danger');
    } finally {
        setButtonLoading(btn, false);
    }
}

// ==================== Zoltar (lucky numbers) ====================

function showZoltar(config) {
    document.getElementById('zoltar-enabled').checked = !!config.enabled;
    document.getElementById('zoltar-address').value = config.address || '';
    document.getElementById('zoltar-token').value = '';
    document.getElementById('zoltar-token-help').textContent =
        config.token_set ? 'A token is saved. Leave blank to keep it.' : 'No token saved yet.';
}

async function loadZoltarSettings() {
    try {
        const result = await apiCall('/api/settings/zoltar', 'GET');
        if (result.success) {
            showZoltar(result.config);
            showLastSend(result.last_send, result.config.enabled);
        }
    } catch (error) { /* tab stays empty */ }
}

const ZOLTAR_GOOD = ['accepted', 'ready'];

function whenText(ts) {
    const d = new Date(ts * 1000);
    const mins = Math.round((Date.now() - d.getTime()) / 60000);
    const ago = mins < 1 ? 'just now' : mins < 60 ? mins + ' min ago'
        : mins < 1440 ? Math.round(mins / 60) + ' h ago' : Math.round(mins / 1440) + ' days ago';
    return d.toLocaleString([], {month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'}) + ' (' + ago + ')';
}

function showLastSend(last, enabled) {
    const el = document.getElementById('zoltar-last-send');
    el.className = '';
    if (!last) {
        el.textContent = enabled ? 'Nothing sent yet.' : 'Nothing sent yet (lucky numbers are off).';
        return;
    }
    const via = last.via ? ' via ' + last.via : '';
    el.textContent = whenText(last.time) + via + ': ' + last.detail + (enabled ? '' : ' (Lucky numbers are off now.)');
    el.className = ZOLTAR_GOOD.includes(last.outcome) ? 'has-text-success-dark' : 'has-text-danger-dark';
}

async function testZoltar() {
    const btn = document.getElementById('btn-test-zoltar');
    const box = document.getElementById('zoltar-test-result');
    setButtonLoading(btn, true);
    try {
        const result = await apiCall('/api/settings/zoltar/test', 'POST');
        const r = result.result || {};
        box.textContent = r.detail || result.error || 'No answer.';
        box.className = 'notification is-light mt-4 ' + (r.ok ? 'is-success' : 'is-danger');
        box.style.display = 'block';
    } catch (error) {
        box.textContent = 'Test failed: ' + error.message;
        box.className = 'notification is-light mt-4 is-danger';
        box.style.display = 'block';
    } finally {
        setButtonLoading(btn, false);
        loadZoltarSettings();
    }
}

async function saveZoltarSettings() {
    const btn = document.getElementById('btn-save-zoltar');
    setButtonLoading(btn, true);
    try {
        const result = await apiCall('/api/settings/zoltar', 'POST', {
            enabled: document.getElementById('zoltar-enabled').checked,
            address: document.getElementById('zoltar-address').value,
            token: document.getElementById('zoltar-token').value
        });
        if (result.success) {
            showZoltar(result.config);
            showNotification('Zoltar settings saved!', 'success');
        } else {
            showNotification(result.error || 'Failed to save settings', 'danger');
        }
    } catch (error) {
        showNotification('Error saving settings: ' + error.message, 'danger');
    } finally {
        setButtonLoading(btn, false);
    }
}
