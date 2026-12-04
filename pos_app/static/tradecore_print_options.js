(function () {
    'use strict';

    if (window.TradeCorePrintOptions) return;
    const copyNode = document.getElementById('tradecorePrintOptionsText');
    const copy = (key, fallback) => copyNode?.dataset?.[key] || fallback;

    function makeModal() {
        let modal = document.getElementById('tradecorePrintOptionsModal');
        if (modal) return modal;
        modal = document.createElement('div');
        modal.id = 'tradecorePrintOptionsModal';
        modal.className = 'fixed inset-0 z-[10000] hidden items-center justify-center bg-slate-950/60 p-4 backdrop-blur-sm';
        modal.innerHTML = `
            <section role="dialog" aria-modal="true" aria-labelledby="tradecorePrintOptionsTitle" class="w-full max-w-md rounded-3xl border border-slate-200 bg-white p-5 shadow-2xl">
                <div class="flex items-start justify-between gap-4">
                    <div><h2 id="tradecorePrintOptionsTitle" class="text-lg font-black text-slate-900"></h2><p id="tradecorePrintOptionsDescription" class="mt-1 text-xs leading-relaxed text-slate-500"></p></div>
                    <button type="button" data-print-close class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-slate-100 text-slate-600" aria-label="${copy('close', 'Close')}">×</button>
                </div>
                <div id="tradecorePrintOptionsActions" class="mt-5 grid gap-2"></div>
                <button type="button" data-print-cancel class="mt-3 w-full rounded-xl border border-slate-200 px-4 py-2.5 text-xs font-bold text-slate-600">${copy('cancel', 'Cancel')}</button>
            </section>`;
        document.body.appendChild(modal);
        modal.addEventListener('click', (event) => {
            if (event.target === modal || event.target.closest('[data-print-close], [data-print-cancel]')) close();
        });
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape' && !modal.classList.contains('hidden')) close();
        });
        return modal;
    }

    function close() {
        const modal = document.getElementById('tradecorePrintOptionsModal');
        if (!modal) return;
        modal.classList.add('hidden');
        modal.classList.remove('flex');
    }

    function open(options = {}) {
        const modal = makeModal();
        const title = modal.querySelector('#tradecorePrintOptionsTitle');
        const description = modal.querySelector('#tradecorePrintOptionsDescription');
        const actions = modal.querySelector('#tradecorePrintOptionsActions');
        title.textContent = options.title || copy('title', 'Choose print option');
        description.textContent = options.description || copy('description', 'Choose a print action for this page.');
        actions.replaceChildren();
        const choices = Array.isArray(options.actions) && options.actions.length
            ? options.actions
            : [{ label: copy('print', 'Continue to browser print'), run: options.onPrint }];
        choices.forEach((choice) => {
            if (typeof choice.run !== 'function') return;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'rounded-2xl bg-purple-700 px-4 py-3 text-left text-sm font-black text-white shadow-sm hover:bg-purple-800';
            const label = document.createElement('span');
            label.className = 'block';
            label.textContent = choice.label || copy('print', 'Continue to browser print');
            button.appendChild(label);
            if (choice.detail) {
                const detail = document.createElement('span');
                detail.className = 'mt-1 block text-[11px] font-medium text-white/80';
                detail.textContent = choice.detail;
                button.appendChild(detail);
            }
            button.addEventListener('click', async () => {
                close();
                await choice.run();
            });
            actions.appendChild(button);
        });
        modal.classList.remove('hidden');
        modal.classList.add('flex');
        modal.querySelector('[data-print-cancel]')?.focus();
    }

    window.TradeCorePrintOptions = {
        open,
        close,
        text: copy,
        requestCurrentPrint(description) {
            open({
                description: description || copy('description', 'Choose a printer or Save as PDF in the browser print dialog.'),
                actions: [{
                    label: copy('print', 'Continue to browser print'),
                    run: () => window.__tradeCoreNativePrint?.()
                }]
            });
        }
    };

    const nativePrint = window.print.bind(window);
    window.__tradeCoreNativePrint = nativePrint;
    window.print = function () {
        open({
            description: copy('description', 'Choose a printer or Save as PDF in the browser print dialog.'),
            actions: [{ label: copy('print', 'Continue to browser print'), run: nativePrint }]
        });
    };

    function printReceipt() {
        const paper = document.querySelector('.receipt-paper');
        const selector = document.getElementById('printSizeSelect');
        const size = selector ? selector.value : '80mm';
        const configs = {
            '58mm': { paperWidth: '58mm', pageWidth: '58mm', padding: '3mm' },
            '80mm': { paperWidth: '80mm', pageWidth: '80mm', padding: '4.5mm' },
            'A4': { paperWidth: '190mm', pageWidth: '210mm', padding: '10mm' }
        };
        const cfg = configs[size] || configs['80mm'];
        if (!paper) return;

        const pageHeight = size === 'A4'
            ? '297mm'
            : Math.min(420, Math.max(160, Math.ceil(paper.scrollHeight * 25.4 / 96 + 6))) + 'mm';
        let printStyle = document.getElementById('tradecoreReceiptPrintStyle');
        if (!printStyle) {
            printStyle = document.createElement('style');
            printStyle.id = 'tradecoreReceiptPrintStyle';
            document.body.appendChild(printStyle);
        }
        printStyle.textContent =
            '@media print {' +
            '@page { size: ' + (size === 'A4' ? 'A4 portrait' : cfg.pageWidth + ' ' + pageHeight) + '; margin: 0; }' +
            'html, body { width: ' + cfg.pageWidth + ' !important; min-width: ' + cfg.pageWidth + ' !important; margin: 0 !important; padding: 0 !important; background: #fff !important; }' +
            'body { display: block !important; }' +
            'body:has(.receipt-page) * { visibility: hidden !important; }' +
            'body:has(.receipt-page) .receipt-page, body:has(.receipt-page) .receipt-paper, body:has(.receipt-page) .receipt-paper * { visibility: visible !important; }' +
            'body:has(.receipt-page) .receipt-page { position: fixed !important; inset: 0 auto auto 0 !important; z-index: 2147483647 !important; width: ' + cfg.pageWidth + ' !important; max-width: none !important; margin: 0 !important; padding: 0 !important; }' +
            'body:has(.receipt-page) .receipt-paper { width: ' + cfg.paperWidth + ' !important; max-width: ' + cfg.paperWidth + ' !important; margin: 0 auto !important; padding: ' + cfg.padding + ' !important; border: 0 !important; border-radius: 0 !important; box-shadow: none !important; background: #fff !important; color: #111827 !important; }' +
            '}';

        const printButton = document.getElementById('printReceiptButton');
        const printFn = window.__tradeCoreNativePrint || window.print;
        const removePrintStyle = () => printStyle && printStyle.remove();
        window.addEventListener('afterprint', removePrintStyle, { once: true });
        try {
            if (typeof printFn !== 'function') throw new Error('Print is unavailable.');
            printFn.call(window);
        } catch (error) {
            removePrintStyle();
            window.alert(printButton?.dataset.printError || 'Print could not be opened. Please use the browser menu to print this receipt.');
        }
    }

    function openReceiptPrintOptions() {
        const options = window.TradeCorePrintOptions;
        if (!options) return printReceipt();
        const selector = document.getElementById('printSizeSelect');
        const selectedSize = selector?.selectedOptions?.[0]?.textContent || selector?.value || '';
        try {
            options.open({
                title: options.text('receiptTitle', 'Receipt print options'),
                description: options.text('receiptDescription', 'Choose whether to print the selected receipt size or download a PDF.'),
                actions: [
                    {
                        label: options.text('receiptPrint', 'Print receipt'),
                        detail: options.text('receiptSize', 'Selected receipt size') + ': ' + selectedSize,
                        run: printReceipt
                    },
                    {
                        label: options.text('receiptPdf', 'Download receipt PDF'),
                        run: () => {
                            const link = document.getElementById('downloadReceiptButton');
                            if (link?.href) window.location.assign(link.href);
                        }
                    }
                ]
            });
        } catch (error) {
            printReceipt();
        }
    }

    function sendReceiptWhatsApp(button) {
        const message = button.dataset.message || '';
        let phone = (button.dataset.phone || '').replace(/\D/g, '');

        if (!phone) {
            phone = window.prompt(button.dataset.phonePrompt || 'Enter the customer WhatsApp number:') || '';
            phone = phone.replace(/\D/g, '');
        }
        if (phone.startsWith('0')) phone = '255' + phone.slice(1);
        else if (phone.startsWith('7')) phone = '255' + phone;

        if (!/^\d{8,15}$/.test(phone)) {
            window.alert(button.dataset.phoneError || 'Enter a valid WhatsApp number.');
            return;
        }

        const url = 'https://wa.me/' + phone + '?text=' + encodeURIComponent(message);
        if (window.innerWidth <= 768 || /Android|webOS|iPhone|iPad|iPod/i.test(navigator.userAgent)) {
            window.location.assign(url);
            return;
        }

        // Avoid noopener here: browsers return null for noopener windows,
        // falsely triggering a current-page navigation fallback.
        let opened = null;
        try { opened = window.open(url, '_blank'); } catch (error) {}
        if (opened) {
            try { opened.opener = null; } catch (error) {}
        } else {
            window.location.assign(url);
        }
    }

    function bindReceiptActions() {
        const printButton = document.getElementById('printReceiptButton');
        const whatsappButton = document.getElementById('whatsappReceiptButton');
        printButton?.addEventListener('click', openReceiptPrintOptions);
        whatsappButton?.addEventListener('click', () => sendReceiptWhatsApp(whatsappButton));
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bindReceiptActions, { once: true });
    } else {
        bindReceiptActions();
    }
})();
