// Runs beside the page, where its scripts cannot reach. Finds elements and reads what a person would see.
() => {
    const words = value => (value ?? "").replace(/\s+/g, " ").trim();
    const parent = node => node.assignedSlot ?? node.parentElement ?? node.getRootNode().host ?? null;
    const within = (outer, node) => { while (node && node !== outer) node = parent(node); return Boolean(node); };

    function* roots(root = document) {
        yield root;
        for (const element of root.querySelectorAll("*")) if (element.shadowRoot) yield* roots(element.shadowRoot);
    }
    function* elements() { for (const root of roots()) yield* root.querySelectorAll("*"); }
    const visible = element => element.checkVisibility({opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true})
        && [...element.getClientRects()].some(box => box.width > 0 && box.height > 0);
    const shown = element => words(element.innerText ?? element.textContent);
    const labelOf = element => element.matches("input[type=submit],input[type=button],input[type=reset]") ? words(element.value) : shown(element);
    const disabled = element => element.matches(":disabled") || Boolean(element.closest("[aria-disabled=true]"));
    const FIELDS = "input:not([type=hidden]),select,textarea,[contenteditable=''],[contenteditable=true],[contenteditable=plaintext-only],"
        + ["textbox", "combobox", "checkbox", "switch", "slider", "spinbutton", "searchbox", "listbox", "radio"].map(role => `[role=${role}]`);
    const describe = element => {
        const text = words(element.getAttribute("aria-label")) || (element.matches("input,select,textarea") ? element.name || element.id : labelOf(element));
        const mark = element.id ? "#" + element.id : element.classList.length ? "." + element.classList[0] : "";
        return element.localName + mark + (text ? ` "${text.length > 60 ? text.slice(0, 57) + "..." : text}"` : "");
    };
    const many = found => `${found.length} elements match: ` + found.slice(0, 3).map(describe).join(", ") + (found.length > 3 ? ", ..." : "");
    const outermost = globalThis.top, frame = () => new Promise(done => requestAnimationFrame(done));
    const box = element => { const {x, y, width, height} = element.getBoundingClientRect(); return [x, y, width, height]; };
    const top = (x, y) => {
        let hit = document.elementFromPoint(x, y);
        while (hit?.shadowRoot) {
            const inner = hit.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === hit) break;
            hit = inner;
        }
        return hit;
    };
    const focused = () => {
        let element = document.activeElement;
        while (element?.shadowRoot?.activeElement) element = element.shadowRoot.activeElement;
        return element;
    };
    const editable = element => element.isContentEditable || element.matches("textarea")
        || element.matches("input") && !["checkbox", "radio", "button", "submit", "reset", "image", "file", "hidden"].includes(element.type);
    // The browser shows its own picker for these, so their value is set as the picker would set it.
    const PICKED = ["date", "time", "datetime-local", "month", "week", "color", "range"];

    // Everything at a point, from the top.
    const layers = (root, x, y) => root.elementsFromPoint(x, y).filter(e => e.getRootNode() === root)
        .flatMap(e => e.shadowRoot ? [...layers(e.shadowRoot, x, y), e] : [e]);
    const scroller = () => document.scrollingElement ?? document.documentElement;
    // A page may react when it is scrolled, but nobody scrolled it here. This listener comes before any of the page's.
    let still = false;
    for (const kind of ["scroll", "scrollend"]) addEventListener(kind, event => { if (still) event.stopImmediatePropagation(); }, true);

    async function putBack(places) {
        still = places.size > 0;
        for (const [element, [left, above]] of places) element.scrollTo({left, top: above, behavior: "instant"});
        if (still) { await frame(); await frame(); still = false; }
    }
    // Whether a person can scroll a box to the side and down. Firefox calls the overflow of a long text field visible.
    const flows = element => { const {overflowX, overflowY} = getComputedStyle(element); return [overflowX, overflowY].map(flow => flow === "auto" || flow === "scroll" || flow === "visible" && element.matches("textarea,select")); };
    // The same for the page, whose window takes over what its root or body says.
    const pageFlows = () => {
        const [root, body] = [document.documentElement, document.body].map(e => e ? getComputedStyle(e) : {});
        const from = root.overflowX === "visible" && root.overflowY === "visible" ? body : root;
        return [from.overflowX, from.overflowY].map(flow => flow !== "hidden" && flow !== "clip");
    };
    // Scroll whatever a person could scroll until the middle of a box is in sight. Remembers where everything was.
    function bring(element, box, places) {
        const page = scroller();
        for (let e = element; e; e = parent(e)) {
            const [across, down] = e === page ? pageFlows() : flows(e);
            if (!across && !down) continue;
            if (!places.has(e)) places.set(e, [e.scrollLeft, e.scrollTop]);
            const area = e === page ? {left: 0, right: innerWidth, top: 0, bottom: innerHeight} : e.getBoundingClientRect(), {left, right, top, bottom} = box();
            e.scrollBy({left: across ? (left + right - area.left - area.right) / 2 : 0, top: down ? (top + bottom - area.top - area.bottom) / 2 : 0, behavior: "instant"});
        }
    }

    // Where the page or an element lies in the document.
    function area(found) {
        const page = document.documentElement;
        if (!found) return [0, 0, Math.max(page.scrollWidth, innerWidth), Math.max(page.scrollHeight, innerHeight)];
        const [x, y, width, height] = box(found[0]), left = Math.floor(x + scrollX), above = Math.floor(y + scrollY);
        return [left, above, Math.ceil(x + scrollX + width) - left, Math.ceil(y + scrollY + height) - above];
    }
    // As much of a box as can be in sight at once, however far the boxes around it are scrolled.
    function room(element, size) {
        const all = [...size], page = scroller();
        for (let e = parent(element); e && e !== page; e = parent(e)) if (flows(e).includes(true)) [e.clientWidth, e.clientHeight].forEach((most, i) => { all[i] = Math.min(all[i], most); });
        return all.every(Boolean) ? all : null;
    }
    const cut = (start, end, size) => Array.from({length: Math.ceil((end - start) / size - .01)}, (_, n) => [start + n * size, Math.min(size, end - start - n * size)]);
    // What a person can scroll to inside a box and does not see now, in parts that can each be in sight as a whole.
    function further(element, places) {
        const scrolls = flows(element), at = () => [element.scrollLeft, element.scrollTop];
        if (element === scroller() || !scrolls.includes(true) || element.scrollWidth <= element.clientWidth && element.scrollHeight <= element.clientHeight || !visible(element)) return [];
        const now = at(), own = [element.clientWidth, element.clientHeight], size = room(element, own);
        if (!size) return [];
        places.set(element, now);
        const to = (left, top) => { element.scrollTo({left, top, behavior: "instant"}); return at(); };
        const first = to(-1e7, -1e7), last = to(1e7, 1e7);
        to(...now);
        if (!scrolls.some((can, i) => can && last[i] - first[i] > 1)) return [];
        const [across, down] = scrolls.map((can, i) => cut(can ? first[i] : now[i], (can ? last[i] : now[i]) + own[i], size[i]));
        const inSight = ([start, size], i) => start >= now[i] - 1 && start + size <= now[i] + own[i] + 1;
        return down.flatMap(y => across.filter(x => !inSight(x, 0) || !inSight(y, 1)).map(x => ({element, x, y, inside: true})));
    }
    // An element that lies in a box that scrolls, in parts as well. Null for one that does not.
    function itself(element) {
        const {width, height} = element.getBoundingClientRect(), page = scroller();
        let e = parent(element);
        while (e && (e === page || !flows(e).includes(true))) e = parent(e);
        const size = e && room(element, [width, height]);
        return size && cut(0, height, size[1]).flatMap(y => cut(0, width, size[0]).map(x => ({element, x, y})));
    }
    function turnTo({element, x, y, inside}, places) {
        if (inside) element.scrollTo({left: x[0], top: y[0], behavior: "instant"});
        const spot = () => {
            const b = element.getBoundingClientRect(), scale = inside && b.width / element.offsetWidth || 1;
            const [left, top] = inside ? [element.clientLeft - element.scrollLeft, element.clientTop - element.scrollTop] : [0, 0];
            return {left: b.left + (left + x[0]) * scale, top: b.top + (top + y[0]) * scale,
                right: b.left + (left + x[0] + x[1]) * scale, bottom: b.top + (top + y[0] + y[1]) * scale};
        };
        if (parent(element)) bring(parent(element), spot, places);
        const {left, top, right, bottom} = spot(), start = Math.floor(left + scrollX), above = Math.floor(top + scrollY);
        return [start, above, Math.ceil(right + scrollX) - start, Math.ceil(bottom + scrollY) - above];
    }

    // What a person sees is decided by drawing. A picture of the place is compared with one in which only the ink of the text
    // is clear. Whatever hides a text, such as a cover, a filter or its own colour, leaves no difference.
    const CONTRAST = 1.3, COLOUR = 96;  // A pixel differs by this ratio of light, or by this much of red, green or blue.
    const INK = 0.02, MARK = 0.005, LEAST = 2;  // Pixels that a letter or digit, and any other sign, needs: a part of the square of the font's size, and at least so many.
    const SPREAD = 3, PART = 0.25;  // Three letters or digits differ in so many rows and columns, and in such a part of their line. A sliver does not.
    const EDGE = 12, NEAR = 2;  // A letter has edges: this part of the font's size away, and at least so many pixels, a pixel differs a quarter as much. A blur has none.
    const DOTS = 4;  // What is no text needs so many pixels.
    const TRIES = 10;  // Pictures of a place that changes by itself.
    const MOMENTS = [0.5, 0, 0.1, 0.2, 0.3, 0.4, 0.6, 0.7, 0.8, 0.9];  // Where in its round an animation without an end is looked at.
    const SILENT = "script,style,noscript,template,title,option,textarea,select";
    const PICTURES = "img,video,canvas,iframe,object,embed,svg,input,select,textarea,button,progress,meter,hr";
    const size = box => Math.max(0, box.right - box.left) * Math.max(0, box.bottom - box.top);
    const both = (a, b) => ({left: Math.max(a.left, b.left), right: Math.min(a.right, b.right), top: Math.max(a.top, b.top), bottom: Math.min(a.bottom, b.bottom)});
    const sized = found => [...found].filter(b => b.width > 0 && b.height > 0);
    const count = (text, letters) => (text.match(letters) ?? []).length;
    // The element from which a text takes its colour.
    const bearer = node => node.assignedSlot ?? node.parentElement ?? node.getRootNode().host;
    const cased = (text, {textTransform: how}, language) => how === "uppercase" ? text.toLocaleUpperCase(language) : how === "lowercase" ? text.toLocaleLowerCase(language)
        : how === "capitalize" ? text.replace(/(?<![\p{L}\p{N}\p{M}'’])\p{L}/gu, letter => letter.toLocaleUpperCase(language)) : text;

    // Something that a person may see: a text, what a style writes before or after an element, or a whole element.
    function unit(host, text, style, boxes, more) {
        const letters = count(text, /[^\s\p{C}]/gu), strong = count(text, /[\p{L}\p{N}]/gu), square = parseFloat(style.fontSize) ** 2;
        const ink = strong * Math.max(LEAST, INK * square) + (letters - strong) * Math.max(LEAST, MARK * square);
        return {host, text, letters, strong, ink, high: parseFloat(style.fontSize), solo: style.textShadow !== "none", boxes, lines: new Set(), done: false, at: -1, spots: null, tries: 0,
            get seen() { return this.lines.size > 0; }, ...more};
    }
    // What a style writes there. The browser does not tell the number of a counter.
    function written(element, pseudo) {
        const style = getComputedStyle(element, pseudo), {content} = style;
        if (!content || content === "none" || content === "normal" || style.display === "none") return null;
        let text = "", counts = false, drawn = /url\(/.test(content + style.backgroundImage + style.maskImage);
        for (const [, string, name, counter] of content.split(/ \/ (?=")/)[0].matchAll(/url\("[^"]*"\)|"((?:[^"\\]|\\.)*)"|attr\(([^\s,)]+)[^)]*\)|(counters?\()/g)) {
            if (counter) counts = true;
            else text += string === undefined ? name ? element.getAttribute(name) ?? "" : "" : string.replace(/\\(.)/g, "$1");
        }
        // The signs of an icon font are a picture and no words.
        const plain = text.replace(/\p{Co}/gu, "");
        if (counts) unread.add(`the number that a style writes in ${describe(element)} was not read`);
        return {text: words(plain) ? cased(plain, style, element.lang || undefined) : "", drawn: drawn || plain !== text, style};
    }
    let unread = new Set();
    // The text of an element in order: strings between its parts, and a unit for each part that a person may see.
    function* parts(node) {
        if (node.nodeType === 3) {
            const host = bearer(node), range = document.createRange();
            range.selectNodeContents(node);
            const boxes = () => sized(range.getClientRects());
            if (!words(node.data) || !host) yield " ";
            else if (boxes().length) { const style = getComputedStyle(host); yield unit(host, cased(node.data, style, host.closest("[lang]")?.lang), style, boxes, {node}); }
            return;
        }
        if (node.nodeType !== 1 || node.matches(SILENT)) return;
        const {display} = getComputedStyle(node);
        if (display === "none") return;
        const apart = node.localName === "br" || !/^(inline|contents|ruby)/.test(display) ? " " : "";
        const from = function* (pseudo) {
            const {text, style} = written(node, pseudo) ?? {};
            if (!text) return;
            const gap = style.display.startsWith("inline") ? "" : " ";
            yield gap;
            // Nobody tells where it lies, so the place of the element is looked at first and then all that is in sight.
            yield unit(node, text, style, () => sized(node.getClientRects()), {pseudo});
            yield gap;
        };
        yield apart;
        yield* from("::before");
        for (const child of node.shadowRoot?.childNodes ?? (node.localName === "slot" && node.assignedNodes().length ? node.assignedNodes() : node.childNodes)) yield* parts(child);
        yield* from("::after");
        yield apart;
    }

    // Whether the browser draws an element at all. One with display: contents has no box of its own.
    const drawable = (element, moving) => getComputedStyle(element).display === "contents"
        ? (moving || getComputedStyle(element).visibility === "visible") && drawable(parent(element), moving) : element.checkVisibility({visibilityProperty: !moving});
    // How much of a box can be in sight at most: what no box around it cuts off that a person cannot scroll.
    function uncut(host, box) {
        let from = "static";
        for (let e = host; e && e !== document.body && e !== document.documentElement; e = parent(e)) {
            const {position, overflowX, overflowY, display} = getComputedStyle(e);
            if (from !== "absolute" || position !== "static") {
                if (flows(e).includes(true)) break;
                if (display !== "inline" && display !== "contents" && (overflowX !== "visible" || overflowY !== "visible")) {
                    const edge = e.getBoundingClientRect();
                    box = both(box, {left: overflowX === "visible" ? -Infinity : edge.left, right: overflowX === "visible" ? Infinity : edge.right,
                        top: overflowY === "visible" ? -Infinity : edge.top, bottom: overflowY === "visible" ? Infinity : edge.bottom});
                }
                from = position;
            }
            if (position === "fixed") break;
        }
        return size(box);
    }
    const need = ({whole, ink}, share) => whole ? DOTS : ink * share;
    // The places of a unit, each with its share of the whole. One without a letter of its own is left out.
    function places(one) {
        const boxes = one.boxes(), all = boxes.reduce((sum, box) => sum + box.width * box.height, 0);
        return boxes.map(({left, right, top, bottom, width, height}, line) => ({left, right, top, bottom, line, share: one.pseudo ? 1 : width * height / all}))
            .filter(({share}, _, {length}) => length === 1 || one.whole || one.pseudo || one.letters * share >= 0.5);
    }
    // What a style draws and what is no text: pictures, controls, icons.
    function* drawings(element, whole) {
        for (const e of [element, ...element.querySelectorAll("*")]) {
            if (e !== element && e.matches(PICTURES)) { yield whole(e); continue; }
            const {backgroundImage, maskImage, listStyleImage} = getComputedStyle(e);
            if (/url\(/.test(backgroundImage + maskImage + listStyleImage) && !words(e.textContent)) yield whole(e);
            for (const pseudo of ["::before", "::after"]) if (written(e, pseudo)?.drawn) yield whole(e, pseudo);
        }
    }

    // Whether a style puts what it writes further away from its element than one can see at once.
    const far = ({host, pseudo}) => {
        const {position, top, left} = getComputedStyle(host, pseudo);
        return position === "absolute" && (parseFloat(top) > innerHeight / 2 || parseFloat(left) > innerWidth / 2);
    };
    // The picture under way: what is in question, and what was changed for it.
    let work = null, reached = null, panes = null;
    const veiled = (element, box) => panes.some(pane => !within(pane, element) && size(both(pane.getBoundingClientRect(), box)) > 0);
    // What shows something else of what lies behind it than that itself, such as a blur, draws from all of its own area.
    // A picture of a part of that would have other colours, so the picture has the whole.
    function widened(box) {
        panes ??= [...roots()].flatMap(root => [...root.querySelectorAll("*")]).filter(e => (getComputedStyle(e).backdropFilter ?? "none") !== "none");
        for (const pane of panes) {
            const area = both(pane.getBoundingClientRect(), view());
            if (size(both(area, box))) box = {left: Math.min(area.left, box.left), top: Math.min(area.top, box.top), right: Math.max(area.right, box.right), bottom: Math.max(area.bottom, box.bottom)};
        }
        const left = Math.floor(box.left), top = Math.floor(box.top);
        return [left, top, Math.min(innerWidth, Math.ceil(box.right)) - left, Math.min(innerHeight, Math.ceil(box.bottom)) - top];
    }
    // The ink of a text is made clear by a highlight, which changes no element and which no style of the page can overrule.
    const MARKED = "proof-harness-text", highlight = new Highlight();
    const INKLESS = `::highlight(${MARKED}) { color: transparent; -webkit-text-fill-color: transparent; -webkit-text-stroke-color: transparent; text-shadow: none; }`;
    // What is selected has a colour of its own that lies above every highlight.
    const UNSELECTED = "::selection { color: transparent !important; -webkit-text-fill-color: transparent !important; text-shadow: none !important; }";
    function putInk() {
        if (getSelection().type === "Range") work.sheet?.replaceSync(INKLESS);
        CSS.highlights.delete(MARKED);
        highlight.clear();
        for (const animation of work.gone.splice(0)) animation.cancel();
    }
    const view = () => ({left: 0, top: 0, right: innerWidth, bottom: innerHeight});
    const open = () => work.questions.flatMap(({any, stages}) => {
        for (const units of stages) {
            if (any && units.some(one => one.seen)) return [];
            const left = units.filter(one => !one.done && !(any && one.seen));
            if (left.length) return left;
        }
        return [];
    });
    // Everything in question that is in sight now, one beside the other, because two texts at one place would be taken for each other.
    function pick() {
        const batch = [];
        for (const one of open()) {
            if (one.at === work.at || batch.length && (work.single || one.solo || Boolean(one.alone) !== Boolean(batch[0].one.alone))) continue;
            const lines = one.alone ? [{...view(), line: 0, share: 1}]
                : places(one).filter(({line}) => !one.lines.has(line)).map(box => ({...box, ...both(box, view())})).filter(box => size(box) >= need(one, box.share));
            if (!lines.length || !one.alone && batch.some(other => other.lines.some(a => lines.some(b => size(both(a, b)) > 0)))) continue;
            batch.push({one, lines: work.single ? lines.slice(0, 1) : lines});
            if (one.solo || work.single) break;
        }
        return batch;
    }
    // Bring the next one into sight. False if nothing is left that could be seen by scrolling.
    async function move() {
        for (;;) {
            const [one] = open();
            if (!one) return false;
            one.spots ??= places(one).map(({line}) => line);
            const spot = one.spots.shift();
            if (one.lines.has(spot)) continue;
            if (spot === undefined) {
                // What a style writes can lie outside its element.
                if (one.pseudo && !one.alone) Object.assign(one, {alone: true, at: -1, spots: null});
                else one.done = true;
                if (one.alone && one.at === -1) return true;
                continue;
            }
            const before = [...work.places].map(([e]) => [e, e.scrollLeft, e.scrollTop]);
            const known = new Map(before.map(([e, ...at]) => [e, at]));
            bring(one.host, () => places(one).find(({line}) => line === spot) ?? one.host.getBoundingClientRect(), work.places);
            if ([...work.places].some(([e, first]) => String([e.scrollLeft, e.scrollTop]) !== String(known.get(e) ?? first))) {
                work.at++;
                await frame();
                return true;
            }
        }
    }
    function hold() {
        for (const {animation, time} of work.moving) {
            const {delay, duration} = animation.effect.getComputedTiming();
            if (duration > 0) animation.currentTime = delay + (Math.max(0, Math.floor((time - delay) / duration)) + MOMENTS[work.moment]) * duration;
        }
    }
    async function next() {
        for (;;) {
            work.batch = pick();
            if (work.batch.length) {
                const all = work.batch.flatMap(({lines}) => lines), edge = (side, most) => most(...all.map(box => box[side]));
                const place = widened({left: edge("left", Math.min), top: edge("top", Math.min), right: edge("right", Math.max), bottom: edge("bottom", Math.max)});
                return [place, JSON.stringify(work.batch.map(({one, lines}) => [one.text, one.high, one.pseudo, lines]))];
            }
            if (await move()) continue;
            if (!work.moving.length || ++work.moment === MOMENTS.length) return null;
            hold();
            work.at++;
            for (const {stages} of work.questions) for (const one of stages.flat()) if (one.possible) Object.assign(one, {done: false, spots: null});
        }
    }
    const light = Float64Array.from({length: 256}, (_, part) => part / 255 <= 0.04045 ? part / 255 / 12.92 : ((part / 255 + 0.055) / 1.055) ** 2.4);
    const bright = (data, i) => 0.2126 * light[data[i]] + 0.7152 * light[data[i + 1]] + 0.0722 * light[data[i + 2]] + 0.05;
    async function pixels(text) {
        const picture = await createImageBitmap(new Blob([Uint8Array.from(atob(text), letter => letter.charCodeAt(0))]), {colorSpaceConversion: "none"});
        const canvas = new OffscreenCanvas(picture.width, picture.height).getContext("2d", {willReadFrequently: true});
        canvas.drawImage(picture, 0, 0);
        const {width, height, data} = canvas.getImageData(0, 0, picture.width, picture.height);
        return {width, height, data, whole: new Uint32Array(data.buffer)};
    }

    const readers = {
        text: element => element.localName === "select" ? sees(element) ? words([...element.selectedOptions].map(o => o.label).join(", ")) : ""
            : element.closest(SILENT) ? shown(element) : words(work.texts.get(element).map(part => part.seen ? part.text : part.host ? "" : part).join("")),
        visible: element => sees(element),
        spoken: shown,
        value: element => {
            if (!("value" in element)) throw new Error(describe(element) + " has no value");
            return element.multiple && element.localName === "select" ? [...element.selectedOptions].map(o => o.value) : element.value;
        },
        checked: element => {
            if (element.matches("input[type=checkbox],input[type=radio]")) return element.checked;
            const state = element.getAttribute("aria-checked") ?? element.getAttribute("aria-pressed") ?? element.getAttribute("aria-selected");
            if (!["true", "false"].includes(state)) throw new Error(describe(element) + " is neither checked nor unchecked");
            return state === "true";
        },
        enabled: element => !disabled(element),
        focused: element => focused() === element
    };

    const sees = element => work.looks.get(element).flat().some(one => one.seen);

    globalThis.rf = {
        words, parent, within, roots, elements, layers, bring, visible, shown, disabled, describe, frame, top, focused, editable, FIELDS,
        shadows: () => [...roots()],
        find(kind, value) {
            const all = [...roots()];
            if (kind === "css") return [...new Set(all.flatMap(root => [...root.querySelectorAll(value)]))];
            if (kind === "test") return all.flatMap(root => [...root.querySelectorAll(`[data-testid="${CSS.escape(value)}"]`)]);
            const wanted = words(value).toLowerCase(), found = [];
            for (const element of elements()) {
                const button = element.matches("input[type=submit],input[type=button],input[type=reset]");
                if (!button && !words(element.textContent).toLowerCase().includes(wanted)) continue;
                if (!element.matches("script,style,noscript,template,head,title,option") && labelOf(element) === words(value) && visible(element)) found.push(element);
            }
            // The innermost element that shows the whole text.
            return found.filter(element => !found.some(other => other !== element && within(element, other)));
        },
        // What a role or a label found, without what is hidden. An empty status message has no size and still counts.
        kept(label, ...found) {
            if (label !== null) for (const element of elements())
                if ([...element.labels ?? []].some(owner => shown(owner) === words(label))) found.push(element);
            return [...new Set(found)].filter(e => e.nodeType === 1 && e.checkVisibility({visibilityProperty: true})
                && (label === null || e.matches(FIELDS)));
        },
        inside: (outer, found) => found.filter(element => element !== outer[0] && within(outer[0], element)),
        why: found => found.length === 1 ? "" : found.length ? many(found) : "no element",
        async aim(found, act) {
            if (found.length !== 1) return {why: found.length ? many(found) : "no element"};
            const [element] = found, name = describe(element), typed = act === "fill";
            if (act === "upload") return element.matches("input[type=file]") ? {} : {never: name + " takes no files"};
            if (!visible(element)) return {why: name + " is not visible"};
            if (act !== "hover" && disabled(element)) return {why: name + " is disabled"};
            if (typed && !editable(element)) return {never: name + " cannot be typed in"};
            if (typed && element.readOnly) return {why: name + " is read-only"};
            if (act === "select") return element.localName === "select" ? {} : {never: name + " is no select element. Click its options"};
            const [x, y, width, height] = box(element);
            // Inside a frame this also moves the page around it.
            if (self !== outermost) element.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
            if (x < 0 || y < 0 || x + width > innerWidth || y + height > innerHeight)
                element.scrollIntoView({block: "center", inline: "center", behavior: "instant"});
            const before = box(element);
            await frame();
            if (String(before) !== String(box(element))) return {why: name + " is moving"};
            const part = [...element.getClientRects()].find(b => b.width > 0 && b.height > 0);
            if (!part) return {why: name + " is not visible"};
            const at = {x: part.x + part.width / 2, y: part.y + part.height / 2}, hit = top(at.x, at.y);
            if (!hit) return {why: name + " is outside the page"};
            if (!within(element, hit) && ![...element.labels ?? []].some(label => within(label, hit)))
                return {why: `${name} is covered by ${describe(hit)}`};
            return {...at, picked: typed && PICKED.includes(element.type), lines: element.localName !== "input"};
        },
        show([element]) {
            const {top: above, bottom} = element.getBoundingClientRect();
            if (bottom < 1 || above > innerHeight - 1) element.scrollIntoView({block: "center", behavior: "instant"});
        },
        // Where a frame's own page begins inside its parent.
        corner([element]) {
            const style = getComputedStyle(element), area = element.getBoundingClientRect(), size = value => parseFloat(value) || 0;
            const across = area.width / element.offsetWidth || 1, down = area.height / element.offsetHeight || 1;
            return [area.x + (element.clientLeft + size(style.paddingLeft)) * across, area.y + (element.clientTop + size(style.paddingTop)) * down, across, down];
        },
        mark([element]) {
            element.focus();
            if (element.select) element.select();
            else getSelection().selectAllChildren(element);
            return focused() === element ? "" : describe(element) + " cannot take the focus";
        },
        focus([element]) {
            element.focus();
            return focused() === element ? "" : describe(element) + " cannot take the focus";
        },
        pick([element], value) {
            element.focus();
            // The page may have replaced the property on this element, as some frameworks do.
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(element, value);
            for (const kind of ["input", "change"]) element.dispatchEvent(new Event(kind, {bubbles: true, composed: kind === "input"}));
            return element.value === value ? "" : `${describe(element)} refuses ${JSON.stringify(value)}`;
        },
        choose([element], wanted) {
            if (wanted.length !== 1 && !element.multiple) return describe(element) + " takes one option";
            const chosen = [];
            for (const value of wanted) {
                const options = [...element.options], named = options.filter(option => words(option.label) === words(value));
                const found = named.length ? named : options.filter(option => option.value === value);
                if (found.length !== 1) return `${found.length || "no"} options are ${JSON.stringify(value)} in ${describe(element)}`;
                if (found[0].disabled || found[0].parentElement.disabled) return `the option ${JSON.stringify(value)} is disabled`;
                chosen.push(found[0]);
            }
            element.focus();
            for (const option of element.options) option.selected = chosen.includes(option);
            for (const kind of ["input", "change"]) element.dispatchEvent(new Event(kind, {bubbles: true, composed: kind === "input"}));
            return "";
        },
        // Say what has to be seen for these observations. Returns the first place to draw, in the window, and what is in question there, or null if there is none.
        async look(found, keys, single, hidden, flat) {
            const texts = new Map(), looks = new Map(), questions = [];
            const whole = (element, pseudo) => unit(element, "", getComputedStyle(element, pseudo), () => sized(element.getClientRects()), {whole: true, pseudo});
            const textsOf = element => {
                if (!texts.has(element)) texts.set(element, element.closest(SILENT) ? [] : [...parts(element)]);
                return texts.get(element).filter(part => part.host && part.letters);
            };
            const moving = document.getAnimations().filter(a => a.playState === "running" && a.effect && a.timeline === document.timeline)
                .map(animation => ({animation, rate: animation.playbackRate, time: animation.currentTime}));
            unread = new Set();
            work = {questions, texts, looks, moving, single, flat, places: new Map(), gone: [], at: 0, moment: 0, forced: [], batch: []};
            still = true;
            for (const {animation} of moving) animation.playbackRate = 0;
            hold();
            // The browser draws some boxes only once they are in sight, and gives them their size then.
            for (const root of roots()) for (const element of root.querySelectorAll("*")) if (getComputedStyle(element).contentVisibility === "auto") {
                const drawn = element.animate({contentVisibility: ["visible", "visible"]}, {duration: 1, fill: "both"});
                drawn.pause();
                work.forced.push(drawn);
            }
            for (const element of found) {
                if (keys.includes("visible") && found.length === 1 || element.localName === "select") {
                    const stages = [textsOf(element), [...drawings(element, whole)]];
                    // A text of which nothing can be seen is not made visible by the box around it.
                    if (!stages[0].length) stages[1].unshift(whole(element));
                    looks.set(element, stages);
                    questions.push({any: true, stages});
                }
                if (keys.includes("text") && found.length === 1 || keys.includes("texts")) questions.push({any: false, stages: [textsOf(element)]});
            }
            // What cannot have enough pixels wherever one scrolls needs no picture.
            const moves = ({host}) => moving.some(({animation: {effect: {target}}}) => target && within(target, host));
            const faint = ({host, pseudo}) => {
                if (pseudo && (Number(getComputedStyle(host, pseudo).opacity) === 0 || getComputedStyle(host, pseudo).visibility !== "visible")) return true;
                for (let e = host; e; e = parent(e)) if (Number(getComputedStyle(e).opacity) === 0) return true;
                return false;
            };
            for (const one of new Set(questions.flatMap(({stages}) => stages.flat()))) {
                one.possible = !hidden && drawable(one.host, moving.length > 0) && (moves(one) || !faint(one) && places(one).some(box => one.pseudo || uncut(one.host, box) >= need(one, box.share)));
                one.done = !one.possible;
            }
            if (!open().length) return null;
            work.sheet = new CSSStyleSheet();
            work.sheet.replaceSync(INKLESS);
            for (const root of roots()) root.adoptedStyleSheets = [...root.adoptedStyleSheets, work.sheet];
            return next();
        },
        // Take away what is in question, and only that.
        hide() {
            const clear = (element, frames, pseudoElement) => {
                const animation = element.animate(Object.fromEntries(Object.entries(frames).map(([name, value]) => [name, [value, value]])), {duration: 1, fill: "both", ...(pseudoElement ? {pseudoElement} : {})});
                animation.pause();
                work.gone.push(animation);
            };
            const filled = new Set();
            for (const {one: {host, node, whole, pseudo}} of work.batch) {
                const style = getComputedStyle(host, pseudo), stuck = value => !/^(transparent|none|rgba\(.*, 0\))$/.test(value);
                // One of the two is enough if a style insists on the other.
                if (whole) clear(host, {opacity: 0, clipPath: "inset(100%)"}, pseudo);
                else {
                    // The ink of a text can be the background of something around it.
                    if (pseudo && style.backgroundClip.includes("text")) clear(host, {backgroundImage: "none", backgroundColor: "transparent"}, pseudo);
                    for (let e = host; e; e = parent(e)) if (!filled.has(e) && getComputedStyle(e).backgroundClip.includes("text")) { filled.add(e); clear(e, {backgroundImage: "none", backgroundColor: "transparent"}); }
                    if (pseudo) clear(host, {color: "transparent"}, pseudo);
                    else highlight.add(new StaticRange({startContainer: node, startOffset: 0, endContainer: node, endOffset: node.length}));
                    if (style.textShadow !== "none") clear(host, {textShadow: "none"}, pseudo);
                    if (host instanceof SVGElement) clear(host, {fill: "transparent", stroke: "transparent"});
                }
                if (whole ? Number(style.opacity) !== 0 && style.clipPath !== "inset(100%)" : style.textShadow !== "none" || pseudo && stuck(style.webkitTextFillColor))
                    throw new Error(`cannot tell whether ${describe(host)} can be seen, because its style forbids to change it for a picture`);
            }
            if (getSelection().type === "Range") work.sheet.replaceSync(INKLESS + UNSELECTED);
            CSS.highlights.set(MARKED, highlight);
        },
        reveal() { putInk(); },
        // Compare the picture with the one without what is in question, and with a third that shows whether the place holds still.
        async judge(pictures, x, y, across, down) {
            if (new Set(pictures).size < 2) { for (const {one} of work.batch) one.at = work.at; return next(); }
            const [before, without, again] = await Promise.all(pictures.map(pixels)), {width, height, data, whole} = before;
            // Where several may lie anywhere and something differs, each is tried by itself.
            const together = work.batch.length > 1 && work.batch[0].one.alone;
            for (const {one, lines} of work.batch) {
                let restless = false;
                for (const line of lines) {
                    const box = both({left: (line.left - x) * across, right: (line.right - x) * across, top: (line.top - y) * down, bottom: (line.bottom - y) * down},
                        {left: 0, top: 0, right: width, bottom: height}), rows = new Set(), columns = new Set();
                    let dots = 0, changing = false;
                    const near = Math.max(NEAR, Math.round(one.high / EDGE));
                    const differs = (row, column) => {
                        if (row < 0 || column < 0 || row >= height || column >= width) return Infinity;
                        const i = 4 * (row * width + column);
                        return Math.abs(data[i] - without.data[i]) + Math.abs(data[i + 1] - without.data[i + 1]) + Math.abs(data[i + 2] - without.data[i + 2]);
                    };
                    const sharp = (row, column) => {
                        const less = differs(row, column) / 4;
                        for (let far = 1; far <= near; far++) if (differs(row, column - far) <= less || differs(row, column + far) <= less
                            || differs(row - far, column) <= less || differs(row + far, column) <= less) return true;
                        return false;
                    };
                    for (let row = Math.floor(box.top); row < Math.ceil(box.bottom); row++) for (let column = Math.floor(box.left); column < Math.ceil(box.right); column++) {
                        const at = row * width + column, i = 4 * at;
                        if (whole[at] !== again.whole[at]) { changing = true; continue; }
                        if (whole[at] === without.whole[at]) continue;
                        const a = bright(data, i), b = bright(without.data, i);
                        if (Math.max(a, b) / Math.min(a, b) < CONTRAST && ![0, 1, 2].some(part => Math.abs(data[i + part] - without.data[i + part]) >= COLOUR)) continue;
                        if (!one.whole && !sharp(row, column)) continue;
                        dots++;
                        rows.add(row);
                        columns.add(column);
                    }
                    const spread = Math.max(SPREAD, PART * (one.pseudo ? one.high : Math.min(line.right - line.left, line.bottom - line.top)));
                    if (dots >= need(one, line.share) && (one.whole || one.strong * line.share < 3 || Math.min(rows.size, columns.size) >= spread)) {
                        if (together) { restless = true; continue; }
                        one.lines.add(line.line);
                        if (work.flat && veiled(one.host, line))
                            unread.add(`whether ${describe(one.host)} can be seen was not proved: ${work.flat} leaves out of its pictures what a style with backdrop-filter does to it`);
                    }
                    else if (changing) restless = true;
                }
                // A place that changes by itself is drawn again, a fixed number of times.
                if (restless) {
                    if (together) one.solo = true;
                    else if (++one.tries >= TRIES) throw new Error(`cannot tell whether ${describe(one.host)} can be seen, because its place never holds still`);
                } else {
                    one.at = work.at;
                    if (!one.whole && places(one).every(({line}) => one.lines.has(line)) || one.alone && one.seen) one.done = true;
                }
            }
            return next();
        },
        // Inside a frame, its element has to be in sight as well. Returns where the place lies in this window, how much of its start is cut off, and how much larger it is here.
        reach([element], place) {
            still = true;
            reached ??= new Map();
            const [x, y, width, height] = place ?? [0, 0, element.clientWidth, element.clientHeight];
            const [,, across, down] = globalThis.rf.corner([element]);
            const spot = () => { const [left, top] = globalThis.rf.corner([element]); return {left: left + x * across, top: top + y * down, right: left + (x + width) * across, bottom: top + (y + height) * down}; };
            bring(element, spot, reached);
            const all = spot(), seen = both(both(all, element.getBoundingClientRect()), view());
            const drawn = widened(seen);
            return size(seen) ? {place: drawn, cut: [(drawn[0] - all.left) / across, (drawn[1] - all.top) / down], scale: [across, down], veiled: veiled(element, seen), whole: size(seen) >= size(all) - 1} : null;
        },
        // Put everything back that was changed for the pictures.
        async rest() {
            if (work) {
                putInk();
                if (work.sheet) for (const root of roots()) root.adoptedStyleSheets = root.adoptedStyleSheets.filter(sheet => sheet !== work.sheet);
            }
            for (const animation of work?.forced.splice(0) ?? []) animation.cancel();
            for (const {animation, rate, time} of work?.moving ?? []) Object.assign(animation, {playbackRate: rate, currentTime: time});
            const all = new Map([...work?.places ?? [], ...reached ?? []]);
            if (work) Object.assign(work, {sheet: null, moving: [], places: new Map()});
            reached = panes = null;
            await putBack(all);
        },
        // Observations of what a finder matched. An absent value is not null, so it is reported apart.
        read(found, keys) {
            const cut = keys.some(key => key === "text" || key === "texts") ? found.flatMap(element => work?.texts.get(element) ?? []).filter(one => one.seen && !one.alone && !places(one).every(({line}) => one.lines.has(line))) : [];
            const away = keys.some(key => key === "text" || key === "texts") ? found.flatMap(element => work?.texts.get(element) ?? []).filter(one => one.pseudo && one.possible && !one.seen && far(one)) : [];
            const notes = [...unread, ...away.map(one => `what a style writes far away from ${describe(one.host)} was not looked for`), ...new Set(cut.map(one => `only some lines of ${describe(one.host)} can be seen, and all were read`))];
            return [keys.map(key => {
                if (key === "count") return {value: found.length};
                if (key === "texts") return {value: found.map(readers.text)};
                if (key === "visible" && !found.length) return {value: false};
                if (found.length !== 1) return {why: found.length ? many(found) : "no element", absent: !found.length};
                const [element] = found;
                if (key.startsWith("@")) {
                    const value = element.getAttribute(key.slice(1));
                    return value === null ? {why: `${describe(element)} has no attribute ${key.slice(1)}`, absent: true} : {value};
                }
                if (!Object.hasOwn(readers, key)) return {never: `unknown observation ${JSON.stringify(key)}`};
                try { return {value: readers[key](element)}; } catch (error) { return {never: error.message}; }
            }), notes];
        },
        body: () => document.body ? [document.body] : [],
        page: () => ({site: location.origin, address: location.pathname + location.search + location.hash, title: document.title}),
        // Pictures show no caret, no half-finished movement and nothing that a step leaves out.
        still(hidden) {
            const sheet = new CSSStyleSheet();
            // Firefox shows a scrollbar for a moment after its box was scrolled.
            sheet.replaceSync("*, *::before, *::after { caret-color: transparent !important; scroll-snap-type: none !important; }"
                + "@supports (-moz-appearance: none) { * { scrollbar-color: transparent transparent !important; } }");
            for (const root of roots()) root.adoptedStyleSheets = [...root.adoptedStyleSheets, sheet];
            const moving = document.getAnimations().filter(a => a.playState === "running");
            for (const animation of moving) { animation.pause(); animation.currentTime = 0; }
            const gone = hidden.map(element => element.animate([{opacity: 0}, {opacity: 0}], {duration: 1, fill: "both"}));
            for (const animation of gone) animation.pause();
            const places = new Map();
            let parts = [];
            globalThis.rf.parts = found => {
                still = true;
                const own = found && itself(found[0]);
                parts = [...own ?? [], ...[...elements()].filter(e => !found || within(found[0], e)).flatMap(e => further(e, places))];
                return [own ? null : area(found), parts.length];
            };
            globalThis.rf.part = async i => { const area = turnTo(parts[i], places); await frame(); await frame(); return area; };
            globalThis.rf.moving = async () => {
                const back = putBack(places);
                for (const animation of gone) animation.cancel();
                for (const root of roots()) root.adoptedStyleSheets = root.adoptedStyleSheets.filter(s => s !== sheet);
                for (const animation of moving) animation.play();
                await back;
            };
        },
        // The frames that a picture shows, and whether a person could scroll to more in this one.
        framed(found) {
            const all = [...elements()].filter(e => e.matches("iframe,frame") && visible(e) && (!found || within(found[0], e)));
            globalThis.rf.frames = all;
            return all.length;
        },
        async more() {
            const page = scroller(), places = new Map(), stuck = [document.documentElement, document.body].map(e => e ? getComputedStyle(e) : {});
            if (page.scrollHeight > page.clientHeight + 1 && !stuck.some(s => s.overflowY === "hidden")) return true;
            if (page.scrollWidth > page.clientWidth + 1 && !stuck.some(s => s.overflowX === "hidden")) return true;
            still = true;
            try { return [...elements()].some(e => further(e, places).length); } finally { await putBack(places); }
        }
    };
}
