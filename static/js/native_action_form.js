(function (global) {
    'use strict';

    function node(tag, text) {
        const item = document.createElement(tag);
        if (text != null) item.textContent = String(text);
        return item;
    }

    function conditionMatches(condition, values) {
        return condition && values[condition.field] === condition.equals;
    }

    function read(container, schema) {
        const values = {};
        const properties = schema && schema.properties || {};
        Object.entries(properties).forEach(([name, field]) => {
            const wrapper = container.querySelector('[data-native-field="' + CSS.escape(name) + '"]');
            if (!wrapper || wrapper.hidden) return;
            const input = wrapper.querySelector('[data-native-input]');
            if (!input) return;
            if (field.type === 'boolean') values[name] = input.checked;
            else if (field.type === 'multiselect') values[name] = Array.from(input.selectedOptions, option => option.value);
            else if (field.type === 'object' && input.type === 'hidden') {
                try { values[name] = JSON.parse(input.value); } catch (_) { values[name] = {}; }
            }
            else if (field.type === 'integer' || field.type === 'number') {
                if (input.value !== '') values[name] = field.type === 'integer' ? Number.parseInt(input.value, 10) : Number(input.value);
            } else if (input.value !== '') values[name] = input.value;
        });
        return values;
    }

    function updateConditions(container, schema) {
        const values = read(container, schema);
        Object.entries(schema && schema.properties || {}).forEach(([name, field]) => {
            if (!field.visible_when) return;
            const wrapper = container.querySelector('[data-native-field="' + CSS.escape(name) + '"]');
            if (!wrapper) return;
            wrapper.hidden = !field.visible_when.every(condition => conditionMatches(condition, values));
            const input = wrapper.querySelector('[data-native-input]');
            if (input) input.required = !wrapper.hidden && (schema.required || []).includes(name);
        });
    }

    function render(container, schema, initialValues) {
        const properties = schema && schema.properties || {};
        const initial = initialValues || {};
        container.replaceChildren();
        Object.entries(properties).forEach(([name, field]) => {
            const wrapper = node('label');
            wrapper.dataset.nativeField = name;
            wrapper.className = 'native-action-field';
            const title = node('span', field.title || name);
            wrapper.append(title);
            let input;
            if (field.type === 'enum' || field.type === 'multiselect') {
                input = node('select');
                input.dataset.nativeInput = 'true';
                if (field.type === 'multiselect') {
                    input.multiple = true;
                    input.size = Math.min(6, Math.max(2, (field.choices || []).length));
                } else {
                    const prompt = node('option', field.placeholder || 'Selecione');
                    prompt.value = '';
                    input.append(prompt);
                }
                (field.choices || []).forEach(choice => {
                    const value = typeof choice === 'string' ? choice : choice.value;
                    const option = node('option', typeof choice === 'string' ? choice : choice.label);
                    option.value = value;
                    option.selected = field.type === 'multiselect'
                        ? (initial[name] || field.default || []).includes(value)
                        : (initial[name] !== undefined ? initial[name] : field.default) === value;
                    input.append(option);
                });
            } else if (field.type === 'boolean') {
                input = node('input');
                input.type = 'checkbox';
                input.checked = initial[name] !== undefined ? initial[name] : !!field.default;
                input.dataset.nativeInput = 'true';
            } else if (field.type === 'string' || field.type === 'integer' || field.type === 'number') {
                input = node('input');
                input.type = field.type === 'string' ? 'text' : 'number';
                input.dataset.nativeInput = 'true';
                if (field.minLength != null) input.minLength = field.minLength;
                if (field.maxLength != null) input.maxLength = field.maxLength;
                if (field.pattern) input.pattern = field.pattern;
                if (field.minimum != null) input.min = field.minimum;
                if (field.maximum != null) input.max = field.maximum;
                if (field.type === 'integer') input.step = '1';
                else if (field.type === 'number') input.step = 'any';
                const value = initial[name] !== undefined ? initial[name] : field.default;
                if (value !== undefined && value !== null) input.value = value;
            } else if (field.type === 'object' && field.properties && !Object.keys(field.properties).length) {
                input = node('input');
                input.type = 'hidden';
                input.value = JSON.stringify(initial[name] || field.default || {});
                input.dataset.nativeInput = 'true';
                wrapper.hidden = true;
            } else {
                throw new Error('unsupported_native_field_type');
            }
            if (field.type !== 'boolean') wrapper.append(input);
            else wrapper.insertBefore(input, title);
            if ((schema.required || []).includes(name)) input.required = true;
            if (field.description) wrapper.append(node('small', field.description));
            container.append(wrapper);
            input.addEventListener('input', () => updateConditions(container, schema));
            input.addEventListener('change', () => updateConditions(container, schema));
        });
        updateConditions(container, schema || {properties: {}});
    }

    global.NightOwlNativeActionForm = Object.freeze({render, read});
}(window));
