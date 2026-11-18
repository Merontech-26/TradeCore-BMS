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
})();
