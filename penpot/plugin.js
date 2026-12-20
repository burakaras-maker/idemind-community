/* SPDX-License-Identifier: MPL-2.0
 * This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */
"use strict";
function requireValue(ok) { if (!ok)
    throw Error("Check the selection, style support and file version."); }
function selection() {
    const map = new Map(), nodes = [];
    function visit(s, parent) {
        requireValue(!map.has(s.id) && map.size < 500 && !s.blocked);
        map.set(s.id, s);
        const v = { x: s.x, y: s.y, width: s.width, height: s.height };
        const f = s.fills;
        if (f !== "mixed" && f.length === 1 && f[0].fillColor && !f[0].fillColorGradient && !f[0].fillImage && !f[0].fillColorRefId)
            v.fill = f[0].fillColor;
        if (s.type === "text") {
            if (s.fontFamily !== "mixed")
                v.fontFamily = s.fontFamily;
            for (const k of ["fontSize", "lineHeight"])
                if (s[k] !== "mixed" && Number.isFinite(Number(s[k])))
                    v[k] = Number(s[k]);
        }
        nodes.push({ id: s.id, parent, name: s.name.slice(0, 96) || s.type, kind: s.type, properties: v, bindings: {} });
        if ("children" in s)
            for (const child of s.children)
                visit(child, s.id);
    }
    for (const s of penpot.selection)
        visit(s, null);
    requireValue(nodes.length);
    return { nodes, map };
}
// Penpot returns fractional measurements even when the editor shows whole pixels.
function matches(field, left, right) {
    if (field === "fill" && typeof left === "string" && typeof right === "string")
        return left.toLowerCase() === right.toLowerCase();
    if ((field === "width" || field === "height") && typeof left === "number" && typeof right === "number")
        return Math.abs(left - right) < 0.001;
    return left === right;
}
function plan(input) {
    const { nodes, map } = selection(), todo = [];
    requireValue(input.nodes.length > 0 && input.nodes.length <= 500);
    const snapshot = new Map(nodes.map(n => [n.id, n]));
    for (const source of input.nodes) {
        const s = map.get(source.id), current = snapshot.get(source.id);
        requireValue(s && current && s.type === source.kind && current.parent === source.parent);
        const props = {};
        for (const [field, path] of Object.entries(source.bindings)) {
            let token = input.tokens;
            for (const name of path.split(".")) {
                requireValue(Object.hasOwn(token, name));
                token = token[name];
            }
            const v = token.$value;
            requireValue(Object.hasOwn(current.properties, field));
            if (field === "fill") {
                requireValue(token.$type === "color" && v.colorSpace === "srgb" && v.components.length === 3 && v.components.every((c) => Number.isFinite(c) && c >= 0 && c <= 1));
                props.fill = "#" + v.components.map((c) => Math.round(c * 255).toString(16).padStart(2, "0")).join("");
            }
            else if (field === "fontFamily") {
                requireValue(token.$type === "fontFamily" && typeof v === "string");
                props.fontFamily = v;
            }
            else if (field === "lineHeight") {
                requireValue(token.$type === "number" && Number.isFinite(v) && v > 0 && v <= 100);
                props[field] = v;
            }
            else {
                requireValue(["width", "height", "fontSize"].includes(field) && token.$type === "dimension" && v.unit === "px" && Number.isFinite(v.value) && v.value > 0 && v.value <= 4096);
                props[field] = v.value;
            }
            if (matches(field, props[field], current.properties[field]))
                delete props[field];
            else
                requireValue(matches(field, current.properties[field], source.properties[field]));
        }
        if (props.fontFamily && s.type === "text") {
            const font = penpot.fonts.findByName(String(props.fontFamily));
            const variant = font?.variants.find(v => v.fontWeight === s.fontWeight && v.fontStyle === (s.fontStyle || "normal"));
            requireValue(font && variant);
            todo.push(() => font.applyToText(s, variant));
        }
        if (props.fontSize && s.type === "text")
            todo.push(() => { s.fontSize = String(props.fontSize); });
        if (props.lineHeight && s.type === "text")
            todo.push(() => { s.lineHeight = String(props.lineHeight); });
        if (props.width || props.height)
            todo.push(() => s.resize(Number(props.width || s.width), Number(props.height || s.height)));
        if (props.fill) {
            const f = s.fills;
            requireValue(f !== "mixed");
            todo.push(() => { s.fills = [{ ...f[0], fillColor: String(props.fill) }]; });
        }
    }
    return todo;
}
function editGroup(fn) {
    const block = penpot.history.undoBlockBegin();
    try {
        fn();
    }
    finally {
        penpot.history.undoBlockFinish(block);
    }
}
penpot.ui.open("Idemind Studio", "", { width: 360, height: 485 });
penpot.ui.onMessage(m => {
    try {
        if (m.op === "export") {
            const { nodes } = selection();
            penpot.ui.sendMessage({ system: { nodes, tokens: {}, components: {} } });
            return;
        }
        if (m.op === "instance") {
            const s = penpot.selection;
            requireValue(s.length === 1);
            const component = s[0].component();
            requireValue(component);
            editGroup(() => { const copy = component.instance(); copy.x = s[0].x + s[0].width + 32; copy.y = s[0].y; penpot.selection = [copy]; });
            penpot.ui.sendMessage({ message: "Placed a linked instance." });
            return;
        }
        if (m.op === "make") {
            const s = penpot.selection;
            requireValue(s.length === 1 && !s[0].blocked && !s[0].component());
            editGroup(() => { penpot.library.local.createComponent(s); });
            penpot.ui.sendMessage({ message: "Created a Penpot component." });
            return;
        }
        requireValue(m.op === "check" || m.op === "apply");
        const tasks = plan(m.system);
        if (m.op === "apply" && tasks.length)
            editGroup(() => tasks.forEach(f => f()));
        penpot.ui.sendMessage({ ready: m.op === "check" && tasks.length > 0, message: tasks.length + " edits " + (m.op === "check" ? "proposed." : "applied. Check layout before delivery.") });
    }
    catch {
        penpot.ui.sendMessage({ message: "Could not complete. Check selection, locks and styles. Undo any partial change." });
    }
});
