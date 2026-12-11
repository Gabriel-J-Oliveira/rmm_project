(() => {
    'use strict';
    const root = document.querySelector('[data-endpoint-detail]');
    const chooser = root?.querySelector('[data-terminal-mode-chooser]');
    if (!root || !chooser) return;

    const available = {
        conpty: root.dataset.terminalConptyAvailable === 'true',
        admin_auth: root.dataset.terminalAdminAuthAvailable === 'true'
    };

    function closeChooser() {
        chooser.hidden = true;
        root.querySelector('[data-terminal-open]')?.focus();
    }

    function dispatchMode(mode) {
        if (!available[mode]) return;
        chooser.hidden = true;
        document.dispatchEvent(new CustomEvent('nightowl:terminal-mode-selected', {detail: {mode}}));
    }

    document.addEventListener('click', event => {
        const openButton = event.target.closest('[data-terminal-open]');
        if (openButton && root.contains(openButton)) {
            event.preventDefault();
            if (openButton.disabled) return;
            const modes = Object.keys(available).filter(mode => available[mode]);
            if (!modes.length) return;
            if (modes.length === 1) {
                dispatchMode(modes[0]);
                return;
            }
            chooser.hidden = false;
            chooser.querySelector('[data-terminal-mode-select]')?.focus();
            return;
        }

        const modeButton = event.target.closest('[data-terminal-mode-select]');
        if (modeButton && chooser.contains(modeButton)) {
            event.preventDefault();
            dispatchMode(modeButton.dataset.terminalModeSelect);
            return;
        }

        if (event.target.closest('[data-terminal-mode-cancel]') || event.target === chooser) {
            closeChooser();
        }
    });

    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !chooser.hidden) closeChooser();
    });
})();
