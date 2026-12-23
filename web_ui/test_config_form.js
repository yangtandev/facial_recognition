// Execute the actual form script with an isolated DOM/network boundary.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const html = readFileSync(join(__dirname, 'templates/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

async function form(config, saveSucceeds = true) {
    const events = new Map();
    const element = (id) => ({
        style: {},
        value: '',
        get valueAsNumber() { return this.value === '' ? NaN : Number(this.value); },
        addEventListener: (event, handler) => events.set(`${id}:${event}`, handler),
    });
    const controls = [
        { name: 'Clothes_detection', type: 'checkbox', checked: false },
        { name: 'Clothes_gate_mode', type: 'select-one', value: 'helmet_and_vest' },
        ...['inCamera.min_face_percent', 'outCamera.min_face_percent', 'max_face_percent'].map(name => ({
            ...element(name), name, type: 'number', dataset: { facePercent: '' }, validity: { valid: true },
        })),
    ];
    const thresholdNames = ['Clothes_confirmation_frames', 'Clothes_helmet_min_confidence', 'Clothes_vest_min_confidence'];
    for (const name of thresholdNames) {
        const control = element(name);
        control.name = name;
        control.type = 'number';
        controls.push(control);
    }
    controls[0].addEventListener = element('detection').addEventListener;
    const ids = { clothesGateMode: controls[1] };
    const schedule = { ...element('schedule'), name: 'Schedule.mode', value: 'schedule' };
    const result = { controls, events, posts: [], restarts: 0, alerts: [] };
    const document = {
        getElementById: (id) => ids[id] ??= element(id),
        querySelectorAll: (selector) => selector === 'input, select' ? controls
            : selector === '[name="Schedule.mode"]' ? [schedule] : [],
        querySelector: (selector) => {
            const control = controls.find((item) => selector === `[name="${item.name}"]`);
            if (control) return control;
            if (selector.startsWith('[name="Schedule.mode"]')) return schedule;
            return element(selector);
        },
    };
    await vm.runInNewContext(script, {
        document,
        FormData: class {},
        URL, console,
        setTimeout: () => {},
        alert: (message) => result.alerts.push(message),
        fetch: async (url, options) => {
            if (url === '/api/config' && options?.method === 'POST') {
                result.posts.push(JSON.parse(options.body));
                return { ok: saveSucceeds, json: async () => ({ success: saveSucceeds, message: 'save failed' }) };
            }
            if (url === '/api/restart') {
                result.restarts++;
                return {};
            }
            return { status: 200, json: async () => structuredClone(config) };
        },
    });
    result.submit = async () => {
        await events.get('configForm:submit')({ preventDefault() {}, target: {} });
    };
    return result;
}

test('old and invalid settings default to strict mode', async () => {
    for (const value of [undefined, null, 'invalid']) {
        const page = await form({ Clothes_gate_mode: value });
        assert.equal(page.controls[1].value, 'helmet_and_vest');
        assert.equal(page.controls[1].disabled, true);
    }
});

test('both modes load and save; detection toggle preserves selection', async () => {
    for (const mode of ['helmet_only', 'helmet_and_vest']) {
        const page = await form({ Clothes_detection: true, Clothes_gate_mode: mode });
        assert.equal(page.controls[1].value, mode);
        assert.equal(page.controls[1].disabled, false);
        const other = mode === 'helmet_only' ? 'helmet_and_vest' : 'helmet_only';
        page.controls[1].value = other;
        page.controls[0].checked = false;
        page.events.get('detection:change')({ target: page.controls[0] });
        assert.equal(page.controls[1].disabled, true);
        await page.submit();
        assert.equal(page.posts[0].Clothes_gate_mode, other);
        assert.equal(page.posts[0].Clothes_detection, false);
        assert.equal(page.restarts, 1);
    }
});

test('failed save does not report success or restart', async () => {
    const page = await form({ Clothes_gate_mode: 'helmet_only' }, false);
    await page.submit();
    assert.equal(page.restarts, 0);
    assert.deepEqual(page.alerts, ['save failed']);
});

test('face widths display one decimal and save the full numeric precision', async () => {
    const page = await form({
        inCamera: { min_face_percent: 15.625 }, outCamera: { min_face_percent: 16 }, max_face_percent: 36,
    });
    const [incoming, outgoing, maximum] = page.controls.slice(2);
    assert.equal(incoming.value, '15.6');
    assert.equal(outgoing.value, '16.0');
    page.events.get(`${incoming.name}:focus`)();
    assert.equal(incoming.value, '15.625');
    incoming.value = '16.125987';
    page.events.get(`${incoming.name}:input`)();
    page.events.get(`${incoming.name}:blur`)();
    assert.equal(incoming.value, '16.1');
    assert.equal(maximum.value, '36.0');
    await page.submit();
    assert.equal(page.posts[0].inCamera.min_face_percent, 16.125987);
    assert.equal(page.posts[0].outCamera.min_face_percent, 16);
    assert.equal(page.posts[0].max_face_percent, 36);
    assert.equal(page.posts[0].min_face_percent, undefined);
});

test('PPE thresholds load and post three independent numeric values', async () => {
    const page = await form({
        Clothes_confirmation_frames: 3, Clothes_helmet_min_confidence: 0.50, Clothes_vest_min_confidence: 0.25,
    });
    const [frames, helmet, vest] = page.controls.slice(-3);
    assert.deepEqual([frames.value, helmet.value, vest.value], [3, 0.50, 0.25]);
    frames.value = '1e1';
    helmet.value = '0.45';
    vest.value = '0.28';
    await page.submit();
    assert.equal(page.posts[0].Clothes_confirmation_frames, 10);
    assert.equal(page.posts[0].Clothes_helmet_min_confidence, 0.45);
    assert.equal(page.posts[0].Clothes_vest_min_confidence, 0.28);
    assert.equal(page.restarts, 1);
});
