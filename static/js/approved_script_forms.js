(() => {
    'use strict';
    const make = (tag, text) => { const node = document.createElement(tag); if (text != null) node.textContent = text; return node; };
    function render(container, schema, initial = {}) {
        container.replaceChildren();
        const properties = schema && schema.properties || {};
        Object.entries(properties).forEach(([name, field]) => {
            const label = make('label');
            label.className = 'approved-script-parameter';
            label.append(make('span', field.title || name));
            let input;
            if (field.type === 'boolean') {
                input = make('input'); input.type = 'checkbox'; input.checked = initial[name] === true;
            } else if (field.type === 'enum' || (field.type === 'string' && Array.isArray(field.enum))) {
                input = make('select');
                (field.enum || []).forEach(value => { const option = make('option', value); option.value = value; input.append(option); });
                input.value = initial[name] || field.default || '';
            } else if (field.type === 'string' || field.type === 'integer') {
                input = make('input'); input.type = field.type === 'string' ? 'text' : 'number';
                if (field.maxLength) input.maxLength = field.maxLength;
                if (field.minLength) input.minLength = field.minLength;
                if (field.pattern) {
                    // HTML pattern has its own regex grammar; the server still applies
                    // the full closed-schema validation for DNS labels.
                    input.pattern = name === 'hostname' ? '[A-Za-z0-9.\\-]+' : field.pattern;
                }
                if (field.minimum != null) input.min = field.minimum;
                if (field.maximum != null) input.max = field.maximum;
                if (field.type === 'integer') input.step = '1';
                if (initial[name] != null) input.value = initial[name];
                if ((schema.required || []).includes(name)) input.required = true;
            } else throw new Error('unsupported_script_parameter_schema');
            input.dataset.scriptParameter = name;
            label.append(input);
            if (field.description) label.append(make('small', field.description));
            container.append(label);
        });
    }
    function read(container, schema) {
        const result = {};
        Object.entries(schema && schema.properties || {}).forEach(([name, field]) => {
            const input = container.querySelector(`[data-script-parameter="${CSS.escape(name)}"]`);
            if (!input) return;
            if (field.type === 'boolean') result[name] = input.checked;
            else if (field.type === 'integer') { if (input.value !== '') result[name] = Number.parseInt(input.value, 10); }
            else if (input.value !== '') result[name] = input.value;
        });
        return result;
    }
    window.NightOwlApprovedScriptForms = Object.freeze({render, read});
})();
