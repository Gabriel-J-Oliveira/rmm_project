const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
    constructor(dataset = {}) {
        this.dataset = dataset;
        this.hidden = true;
        this.disabled = false;
        this.listeners = {};
        this.focused = false;
    }
    addEventListener(type, listener) { this.listeners[type] = listener; }
    focus() { this.focused = true; }
    contains(element) { return this.children?.includes(element) || false; }
    closest(selector) {
        if (selector === '[data-terminal-open]' && this.dataset.terminalOpen) return this;
        if (selector === '[data-terminal-mode-select]' && this.dataset.terminalModeSelect) return this;
        if (selector === '[data-terminal-mode-cancel]' && this.dataset.terminalModeCancel) return this;
        return null;
    }
    querySelector(selector) {
        if (selector === '[data-terminal-mode-chooser]') return this.children?.find(item => item.dataset.terminalModeChooser) || null;
        if (selector === '[data-terminal-mode-select]') return this.children?.find(item => item.dataset.terminalModeSelect) || null;
        if (selector === '[data-terminal-open]') return this.openButton || null;
        return null;
    }
}

function setup({conpty, adminAuth}) {
    const root = new Element({terminalConptyAvailable: String(conpty), terminalAdminAuthAvailable: String(adminAuth)});
    const chooser = new Element({terminalModeChooser: true});
    const open = new Element({terminalOpen: true});
    const admin = new Element({terminalModeSelect: 'admin_auth'});
    const assisted = new Element({terminalModeSelect: 'conpty'});
    const cancel = new Element({terminalModeCancel: true});
    root.openButton = open;
    root.children = [open, chooser];
    chooser.children = [admin, assisted, cancel].filter(item => item === admin ? adminAuth : item === assisted ? conpty : true);
    const listeners = {};
    const selected = [];
    const document = {
        querySelector(selector) { return selector === '[data-endpoint-detail]' ? root : null; },
        addEventListener(type, listener) { (listeners[type] ||= []).push(listener); },
        dispatchEvent(event) { selected.push(event.detail.mode); }
    };
    vm.runInNewContext(fs.readFileSync('static/js/endpoint_terminal_mode.js', 'utf8'), {
        document,
        CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init.detail; } }
    });
    function click(target) {
        const event = {target, preventDefault() { this.defaultPrevented = true; }};
        for (const listener of listeners.click || []) listener(event);
        return event;
    }
    function pressEscape() {
        for (const listener of listeners.keydown || []) listener({key: 'Escape'});
    }
    return {root, chooser, open, admin, assisted, cancel, selected, click, pressEscape};
}

const both = setup({conpty: true, adminAuth: true});
both.click(both.open);
assert.equal(both.chooser.hidden, false, 'button opens the mode chooser when both modes are available');
assert.deepEqual(both.selected, [], 'opening the chooser does not create or request a session');
both.click(both.admin);
assert.equal(both.chooser.hidden, true);
assert.deepEqual(both.selected, ['admin_auth']);
both.click(both.open);
both.click(both.assisted);
assert.deepEqual(both.selected, ['admin_auth', 'conpty'], 'each choice dispatches only its own mode');

const refreshed = setup({conpty: false, adminAuth: true});
const replacedButton = new Element({terminalOpen: true});
refreshed.root.children = [replacedButton, refreshed.chooser];
refreshed.click(replacedButton);
assert.deepEqual(refreshed.selected, ['admin_auth'], 'delegated handler survives replacement of the button during refresh');
const disabled = new Element({terminalOpen: true});
disabled.disabled = true;
refreshed.root.children = [disabled, refreshed.chooser];
refreshed.click(disabled);
assert.deepEqual(refreshed.selected, ['admin_auth'], 'disabled button cannot dispatch a mode');

const assistedOnly = setup({conpty: true, adminAuth: false});
assistedOnly.click(assistedOnly.open);
assert.deepEqual(assistedOnly.selected, ['conpty'], 'single available mode opens directly');
const adminOnly = setup({conpty: false, adminAuth: true});
adminOnly.click(adminOnly.open);
assert.deepEqual(adminOnly.selected, ['admin_auth'], 'single administrative mode opens directly');
both.click(both.open);
both.pressEscape();
assert.equal(both.chooser.hidden, true, 'Escape closes the chooser');
assert.equal(both.open.focused, true, 'Escape returns focus to the launch button');

console.log('terminal mode launcher: single and dual-mode routing, delegated click after refresh, disabled state and dismissal OK');
