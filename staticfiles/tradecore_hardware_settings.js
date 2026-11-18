(function () {
    'use strict';

    const root = document.getElementById('tradecoreHardwareSettings');
    if (!root || root.dataset.initialized === 'true') return;
    root.dataset.initialized = 'true';

    const userScope = String(document.body?.dataset?.tradecoreUser || 'session').replace(/[^a-zA-Z0-9_-]/g, '');
    const DEVICE_KEY = `tradecore_printer_device_${userScope}_v2`;
    const QUEUE_KEY = `tradecore_default_printer_${userScope}_v2`;
    const TOKEN_KEY = `tradecore_pos5820_bridge_token_${userScope}`;
    const BRIDGE = 'http://127.0.0.1:8765';
    const $ = (id) => document.getElementById(id);
    const deviceStatus = $('tradecorePrinterDeviceStatus');
    const bridgeStatus = $('tradecorePrinterBridgeStatus');
    const queueSelect = $('tradecorePrinterQueue');

    function message(key, fallback) {
        return root.dataset[key] || fallback;
    }

    function setStatus(node, text, state) {
        if (!node) return;
        node.textContent = String(text || '');
        node.dataset.state = state || 'info';
    }

    function storageRead(key) {
        try {
            let value = localStorage.getItem(key);
            if (value) return value;
            const legacyKey = key === QUEUE_KEY
                ? 'tradecore_default_printer_v1'
                : key === DEVICE_KEY ? 'tradecore_printer_device_v1' : '';
            if (!legacyKey) return null;
            value = localStorage.getItem(legacyKey);
            if (value) {
                localStorage.setItem(key, value);
                localStorage.removeItem(legacyKey);
            }
            return value;
        } catch (_) { return null; }
    }

    function storageWrite(key, value) {
        try { localStorage.setItem(key, value); return true; } catch (_) { return false; }
    }

    function saveDevice(device) {
        const value = {
            transport: device.transport,
            vendorId: Number(device.vendorId || 0),
            productId: Number(device.productId || 0),
            productName: String(device.productName || ''),
            manufacturerName: String(device.manufacturerName || ''),
            deviceId: String(device.deviceId || ''),
            serviceUuid: String(device.serviceUuid || ''),
            characteristicUuid: String(device.characteristicUuid || ''),
            savedAt: new Date().toISOString()
        };
        if (!storageWrite(DEVICE_KEY, JSON.stringify(value))) {
            setStatus(deviceStatus, message('storageError', 'This browser could not save printer settings.'), 'error');
            return;
        }
        renderSavedDevice(value, true);
    }

    function savedDevice() {
        try {
            const value = JSON.parse(storageRead(DEVICE_KEY) || 'null');
            return value && typeof value === 'object' ? value : null;
        } catch (_) { return null; }
    }

    function renderSavedDevice(value, connected) {
        if (!value) {
            setStatus(deviceStatus, message('noDevice', 'No browser device selected.'), 'info');
            return;
        }
        const ids = [value.vendorId, value.productId]
            .map((id) => Number(id || 0).toString(16).toUpperCase().padStart(4, '0'))
            .join(':');
        const name = value.productName || value.manufacturerName || value.transport;
        const state = connected
            ? message('deviceConnected', 'Device permission is available in this browser.')
            : message('deviceSaved', 'Device details are saved in this browser; reconnect it if needed.');
        setStatus(deviceStatus, `${name} · ${value.transport.toUpperCase()} · ${ids} · ${state}`, connected ? 'success' : 'info');
    }

    async function pairUsb() {
        if (!window.isSecureContext) {
            setStatus(deviceStatus, message('secureContext', 'USB pairing needs HTTPS or localhost.'), 'error');
            return;
        }
        if (!navigator.usb || typeof navigator.usb.requestDevice !== 'function') {
            setStatus(deviceStatus, message('usbUnsupported', 'This browser does not support WebUSB printer discovery.'), 'error');
            return;
        }
        try {
            const device = await navigator.usb.requestDevice({ filters: [{ classCode: 0x07 }] });
            saveDevice({
                transport: 'usb',
                vendorId: device.vendorId,
                productId: device.productId,
                productName: device.productName,
                manufacturerName: device.manufacturerName
            });
        } catch (error) {
            if (error && error.name === 'NotFoundError') {
                setStatus(deviceStatus, message('usbNoMatch', 'No printer-class USB device was selected. Some printers use vendor-specific USB interfaces; use the local print queue if this device is not listed.'), 'info');
                return;
            }
            setStatus(deviceStatus, error?.message || message('pairFailed', 'USB pairing failed.'), 'error');
        }
    }

    async function pairBluetooth() {
        if (!window.isSecureContext) {
            setStatus(deviceStatus, message('secureContext', 'Bluetooth pairing needs HTTPS or localhost.'), 'error');
            return;
        }
        if (!navigator.bluetooth || typeof navigator.bluetooth.requestDevice !== 'function') {
            setStatus(deviceStatus, 'This browser does not support Web Bluetooth LE. Use the local CUPS print bridge.', 'error');
            return;
        }
        const serviceUuid = String($('tradecoreBleServiceUuid')?.value || '').trim();
        const characteristicUuid = String($('tradecoreBleCharacteristicUuid')?.value || '').trim();
        if (!serviceUuid || !characteristicUuid) {
            setStatus(deviceStatus, 'Enter the printer BLE service and writable characteristic UUIDs from its manufacturer.', 'error');
            return;
        }
        try {
            const device = await navigator.bluetooth.requestDevice({ acceptAllDevices: true, optionalServices: [serviceUuid] });
            saveDevice({ transport: 'bluetooth', deviceId: device.id, productName: device.name || 'Bluetooth LE printer', serviceUuid, characteristicUuid });
        } catch (error) {
            if (error?.name === 'NotFoundError') return;
            setStatus(deviceStatus, error?.message || message('pairFailed', 'Bluetooth pairing failed.'), 'error');
        }
    }

    async function pairSerial() {
        if (!window.isSecureContext) {
            setStatus(deviceStatus, message('secureContext', 'Serial pairing needs HTTPS or localhost.'), 'error');
            return;
        }
        if (!navigator.serial || typeof navigator.serial.requestPort !== 'function') {
            setStatus(deviceStatus, message('serialUnsupported', 'This browser does not support Web Serial device discovery.'), 'error');
            return;
        }
        try {
            const port = await navigator.serial.requestPort();
            const info = typeof port.getInfo === 'function' ? port.getInfo() : {};
            const vendorId = info.usbVendorId || 0;
            const productId = info.usbProductId || 0;
            saveDevice({
                transport: 'serial',
                vendorId,
                productId,
                productName: vendorId ? `USB/Serial ${vendorId.toString(16).toUpperCase()}` : 'Serial device'
            });
        } catch (error) {
            if (error && error.name === 'NotFoundError') return;
            setStatus(deviceStatus, error?.message || message('pairFailed', 'Serial pairing failed.'), 'error');
        }
    }

    async function refreshDevicePermission() {
        const value = savedDevice();
        if (!value) {
            renderSavedDevice(null, false);
            return;
        }
        try {
            if (value.transport === 'usb' && navigator.usb?.getDevices) {
                const devices = await navigator.usb.getDevices();
                const connected = devices.some((device) =>
                    Number(device.vendorId) === Number(value.vendorId)
                    && Number(device.productId) === Number(value.productId)
                );
                renderSavedDevice(value, connected);
                return;
            }
            if (value.transport === 'serial' && navigator.serial?.getPorts) {
                const ports = await navigator.serial.getPorts();
                const connected = ports.some((port) => {
                    const info = typeof port.getInfo === 'function' ? port.getInfo() : {};
                    return Number(info.usbVendorId || 0) === Number(value.vendorId || 0)
                        && Number(info.usbProductId || 0) === Number(value.productId || 0);
                });
                renderSavedDevice(value, connected);
                return;
            }
        } catch (_) { /* Keep the saved selection visible when a browser hides its device list. */ }
        renderSavedDevice(value, false);
    }

    async function bridgeToken() {
        let token = '';
        try {
            token = sessionStorage.getItem(TOKEN_KEY) || '';
            if (!token) {
                token = sessionStorage.getItem('tradecore_pos5820_bridge_token') || '';
                if (token) {
                    sessionStorage.setItem(TOKEN_KEY, token);
                    sessionStorage.removeItem('tradecore_pos5820_bridge_token');
                }
            }
        } catch (_) {}
        if (!token) {
            token = window.prompt(message('bridgeTokenPrompt', 'Paste the temporary token printed by the TradeCore local print bridge.')) || '';
            if (!token) return '';
            try { sessionStorage.setItem(TOKEN_KEY, token); } catch (_) {}
        }
        return token.trim();
    }

    async function refreshQueues() {
        const token = await bridgeToken();
        if (!token) return;
        setStatus(bridgeStatus, message('loadingQueues', 'Loading local print queues…'), 'info');
        try {
            const response = await fetch(`${BRIDGE}/printers`, {
                method: 'GET',
                mode: 'cors',
                credentials: 'omit',
                cache: 'no-store',
                headers: { Authorization: `Bearer ${token}` }
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok || !data.ok) {
                if (response.status === 401) {
                    try { sessionStorage.removeItem(TOKEN_KEY); } catch (_) {}
                }
                throw new Error(data.error || message('bridgeUnavailable', 'Local TSPL print bridge is unavailable.'));
            }
            const savedQueue = storageRead(QUEUE_KEY) || data.default_printer || '';
            queueSelect.replaceChildren();
            (Array.isArray(data.printers) ? data.printers : []).forEach((name) => {
                const option = document.createElement('option');
                option.value = String(name);
                option.textContent = String(name);
                queueSelect.appendChild(option);
            });
            if (!queueSelect.options.length) throw new Error(message('noQueues', 'No CUPS printer queues were reported by the bridge.'));
            queueSelect.value = [...queueSelect.options].some((option) => option.value === savedQueue)
                ? savedQueue
                : (data.default_printer || queueSelect.options[0].value);
            setStatus(bridgeStatus, message('queuesLoaded', 'Local print queues loaded. Select a default queue and save.'), 'success');
        } catch (error) {
            setStatus(bridgeStatus, error?.message || message('bridgeUnavailable', 'Local TSPL print bridge is unavailable.'), 'error');
        }
    }

    function saveQueue() {
        if (!queueSelect?.value) {
            setStatus(bridgeStatus, message('noQueues', 'Load printer queues first.'), 'error');
            return;
        }
        if (storageWrite(QUEUE_KEY, queueSelect.value)) {
            setStatus(bridgeStatus, message('queueSaved', 'Default print queue saved in this browser.'), 'success');
        } else {
            setStatus(bridgeStatus, message('storageError', 'This browser could not save printer settings.'), 'error');
        }
    }

    function escposTestBytes() {
        return new Uint8Array([0x1b,0x40,0x1b,0x61,0x01,...new TextEncoder().encode('TradeCore test print\nUSB / Bluetooth\n\n'),0x1b,0x61,0x00,...new TextEncoder().encode(new Date().toLocaleString()+'\n\n'),0x1d,0x56,0x00]);
    }

    async function usbTestPrint(profile) {
        if (!navigator.usb?.getDevices) throw new Error('WebUSB is unavailable; use the local print queue.');
        const devices = await navigator.usb.getDevices();
        const device = devices.find((item) => Number(item.vendorId) === Number(profile.vendorId) && Number(item.productId) === Number(profile.productId));
        if (!device) throw new Error('USB permission is not active. Pair this printer again.');
        await device.open();
        if (!device.configuration) await device.selectConfiguration(1);
        const iface = device.configuration?.interfaces?.map(item => ({ item, alternate: item.alternates.find(alt => alt.interfaceClass === 0x07) })).find(pair => pair.alternate);
        if (!iface) { await device.close(); throw new Error('No USB printer-class bulk interface is available. Use the local print queue.'); }
        const endpoint = iface.alternate.endpoints.find(item => item.direction === 'out' && item.type === 'bulk');
        if (!endpoint) { await device.close(); throw new Error('No USB bulk output endpoint is available. Use the local print queue.'); }
        await device.claimInterface(iface.item.interfaceNumber);
        if (iface.alternate.alternateSetting) await device.selectAlternateInterface(iface.item.interfaceNumber, iface.alternate.alternateSetting);
        const result = await device.transferOut(endpoint.endpointNumber, escposTestBytes());
        await device.releaseInterface(iface.item.interfaceNumber).catch(() => {});
        await device.close().catch(() => {});
        if (result.status !== 'ok') throw new Error('USB printer rejected the ESC/POS test bytes.');
        return 'ESC/POS test receipt sent directly over USB.';
    }

    async function bluetoothTestPrint(profile) {
        if (!navigator.bluetooth?.requestDevice) throw new Error('Web Bluetooth LE is unavailable; use the local print queue.');
        const options = { acceptAllDevices: true, optionalServices: [profile.serviceUuid] };
        let device = null;
        if (navigator.bluetooth.getDevices) {
            const paired = await navigator.bluetooth.getDevices();
            device = paired.find(item => item.id === profile.deviceId) || null;
        }
        if (!device) device = await navigator.bluetooth.requestDevice(options);
        const server = await device.gatt.connect();
        try {
            const service = await server.getPrimaryService(profile.serviceUuid);
            const characteristic = await service.getCharacteristic(profile.characteristicUuid);
            const bytes = escposTestBytes();
            for (let offset = 0; offset < bytes.length; offset += 20) {
                const chunk = bytes.slice(offset, offset + 20);
                if (characteristic.writeValueWithoutResponse) await characteristic.writeValueWithoutResponse(chunk);
                else if (characteristic.writeValueWithResponse) await characteristic.writeValueWithResponse(chunk);
                else await characteristic.writeValue(chunk);
                await new Promise(resolve => setTimeout(resolve, 25));
            }
        } finally {
            if (device.gatt.connected) device.gatt.disconnect();
        }
        return 'ESC/POS test receipt sent over Bluetooth LE.';
    }

    async function testEscposBridge() {
        const token = await bridgeToken();
        if (!token) return;
        const queue = queueSelect?.value || storageRead(QUEUE_KEY) || '';
        if (!queue) { setStatus(bridgeStatus, message('noQueues', 'Load and select a printer queue first.'), 'error'); return; }
        setStatus(bridgeStatus, 'Sending one fixed ESC/POS receipt to the local queue…', 'info');
        try {
            const response = await fetch(`${BRIDGE}/print-escpos-test`, {method:'POST',mode:'cors',credentials:'omit',headers:{Authorization:`Bearer ${token}`,'Content-Type':'application/json'},body:JSON.stringify({printer:queue})});
            const data = await response.json().catch(() => ({}));
            if (!response.ok || !data.ok) { if (response.status === 401) { try { sessionStorage.removeItem(TOKEN_KEY); } catch (_) {} } throw new Error(data.error || 'ESC/POS bridge test failed.'); }
            setStatus(bridgeStatus, data.message || 'One ESC/POS test receipt was accepted by the local queue.', 'success');
        } catch (error) { setStatus(bridgeStatus, error?.message || 'ESC/POS bridge test failed.', 'error'); }
    }

    async function testPrint() {
        const profile = savedDevice();
        if (profile?.transport === 'usb') {
            setStatus(bridgeStatus, 'Sending one ESC/POS test receipt directly over USB…', 'info');
            try { setStatus(bridgeStatus, await usbTestPrint(profile), 'success'); }
            catch (error) { setStatus(bridgeStatus, error?.message || 'USB test print failed.', 'error'); }
            return;
        }
        if (profile?.transport === 'bluetooth') {
            setStatus(bridgeStatus, 'Sending one ESC/POS test receipt over Bluetooth LE…', 'info');
            try { setStatus(bridgeStatus, await bluetoothTestPrint(profile), 'success'); }
            catch (error) { setStatus(bridgeStatus, error?.message || 'Bluetooth test print failed.', 'error'); }
            return;
        }
        const token = await bridgeToken();
        if (!token) return;
        const queue = queueSelect?.value || storageRead(QUEUE_KEY) || '';
        if (!queue) {
            setStatus(bridgeStatus, message('noQueues', 'Load and select a printer queue first.'), 'error');
            return;
        }
        setStatus(bridgeStatus, message('testSending', 'Sending one TSPL test label…'), 'info');
        try {
            const response = await fetch(`${BRIDGE}/print`, {
                method: 'POST',
                mode: 'cors',
                credentials: 'omit',
                headers: {
                    Authorization: `Bearer ${token}`,
                    'Content-Type': 'application/json'
                },
                body: JSON.stringify({
                    printer: queue,
                    width_mm: 40,
                    height_mm: 20,
                    product_name: 'TradeCore test',
                    barcode: 'TC001'
                })
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok || !data.ok) {
                if (response.status === 401) {
                    try { sessionStorage.removeItem(TOKEN_KEY); } catch (_) {}
                }
                throw new Error(data.error || message('testFailed', 'Test print failed.'));
            }
            setStatus(bridgeStatus, data.message || message('testSuccess', 'One test label was accepted by the local printer queue.'), 'success');
        } catch (error) {
            setStatus(bridgeStatus, error?.message || message('testFailed', 'Test print failed.'), 'error');
        }
    }

    $('tradecorePairUsbButton')?.addEventListener('click', pairUsb);
    $('tradecorePairSerialButton')?.addEventListener('click', pairSerial);
    $('tradecorePairBluetoothButton')?.addEventListener('click', pairBluetooth);
    $('tradecoreRefreshPrinterQueuesButton')?.addEventListener('click', refreshQueues);
    $('tradecoreSavePrinterQueueButton')?.addEventListener('click', saveQueue);
    $('tradecoreTestPrinterButton')?.addEventListener('click', testPrint);
    $('tradecoreTestEscposBridgeButton')?.addEventListener('click', testEscposBridge);
    $('tradecoreForgetPrinterButton')?.addEventListener('click', () => {
        try { localStorage.removeItem(DEVICE_KEY); } catch (_) {}
        renderSavedDevice(null, false);
    });
    window.TradeCoreHardwareSettings = { refresh: refreshDevicePermission, refreshQueues };
    refreshDevicePermission();
    if (queueSelect) {
        const savedQueue = storageRead(QUEUE_KEY);
        if (savedQueue) queueSelect.value = savedQueue;
    }
})();
