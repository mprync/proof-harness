// Runs beside the page and lists what a person could not read, reach or be told about. Measures, and never judges taste.
(...left) => {
    const {words, parent, within, roots, elements, visible, disabled, describe, editable, focused, frame, layers, bring, FIELDS} = rf;
    const skipped = left.flat(), kept = element => !skipped.some(outer => within(outer, element));
    const page = document.documentElement, scroller = document.scrollingElement ?? page;
    const styles = new Map(), style = element => styles.get(element) ?? styles.set(element, getComputedStyle(element)).get(element);
    const brush = document.createElement("canvas").getContext("2d", {willReadFrequently: true});
    const found = Object.fromEntries(["clipped", "overlapping", "sideways", "unnamed", "targets", "duplicates", "language", "title", "unmeasured"].map(kind => [kind, []]));
    const report = (kind, text) => { if (!found[kind].includes(text)) found[kind].push(text); };
    const ancestors = element => { const all = []; for (; element; element = parent(element)) all.push(element); return all; };
    const stops = flow => flow === "hidden" || flow === "clip";
    // A focused field shows its caret, which the pictures below leave out.
    const carets = new Map([...elements()].filter(editable).map(element => [element, colour(style(element).caretColor)[3] > 0]));
    rf.still([]);

    function colour(value) {
        const plain = value.match(/^rgba?\((\d+), (\d+), (\d+)(?:, ([\d.]+))?\)$/);
        if (plain) return [+plain[1], +plain[2], +plain[3], +(plain[4] ?? 1)];
        brush.clearRect(0, 0, 1, 1);
        brush.fillStyle = value;
        brush.fillRect(0, 0, 1, 1);
        const [r, g, b, a] = brush.getImageData(0, 0, 1, 1).data;
        return [r, g, b, a / 255];
    }

    // Texts, line by line. The boxes of lines are higher than their letters and may touch without harm.
    function lines(node, element) {
        const range = document.createRange();
        range.selectNodeContents(node);
        brush.font = style(element).font;
        const size = brush.measureText(node.data);
        const above = Math.max(0, size.fontBoundingBoxAscent - size.actualBoundingBoxAscent), below = Math.max(0, size.fontBoundingBoxDescent - size.actualBoundingBoxDescent);
        return [...range.getClientRects()].filter(b => b.width > 0 && b.height > 0)
            .map(({left, right, top, bottom}) => ({left, right, top: top + above, bottom: Math.max(top + above + 1, bottom - below)}));
    }

    // Whether a box inside an element can be seen, if need be after scrolling: "whole", "cut", or "hidden" on purpose in
    // one of the usual ways. Also the part of it that the element's surroundings leave.
    function shows(element, {left, right, top, bottom}) {
        const part = state => ({state, left, right, top, bottom});
        const holds = ({transform, perspective, filter, contain}) => transform !== "none" || perspective !== "none" || filter !== "none" || contain.includes("paint");
        let state = "whole", escape = null;
        for (const at of ancestors(element)) {
            const look = style(at);
            if (escape === "absolute" && look.position !== "static" || holds(look)) escape = null;
            if (!escape && at !== page && at !== document.body && !["inline", "contents"].includes(look.display)) {
                const area = at.getBoundingClientRect(), x = area.left + at.clientLeft, y = area.top + at.clientTop;
                for (const [flow, low, high, from, size] of [[look.overflowX, left, right, x, at.clientWidth], [look.overflowY, top, bottom, y, at.clientHeight]]) {
                    if (stops(flow) && size <= 2) return part("hidden");
                    if (stops(flow) && (low < from - 1 || high > from + size + 1)) state = "cut";
                    // What lies beyond can be scrolled to, so only the part in sight meets the next edge.
                    if (!stops(flow) && flow !== "visible" && (high <= from || low >= from + size)) return part(state);
                }
                if (look.overflowX !== "visible") [left, right] = [Math.max(left, x), Math.min(right, x + at.clientWidth)];
                if (look.overflowY !== "visible") [top, bottom] = [Math.max(top, y), Math.min(bottom, y + at.clientHeight)];
                if (left >= right || top >= bottom) return part(state);
            }
            if (["fixed", "absolute"].includes(look.position)) escape = look.position;
        }
        if (right + scrollX <= 0 || bottom + scrollY <= 0) return part("hidden");
        const narrow = [page, document.body].some(e => stops(style(e).overflowX));
        if (left + scrollX < -1 || top + scrollY < -1 || narrow && right + scrollX > scroller.clientWidth + 1) state = "cut";
        [left, top] = [Math.max(left, -scrollX), Math.max(top, -scrollY)];
        if (narrow) right = Math.min(right, scroller.clientWidth - scrollX);
        return part(state);
    }

    const texts = [];
    for (const root of [...roots()]) {
        const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        for (let node = walk.nextNode(); node; node = walk.nextNode()) {
            const element = node.parentElement, now = node;
            if (!element || !words(node.data) || element.closest("script,style,noscript,template,title,option") || !visible(element) || !kept(element)) continue;
            if (element.closest("svg")) { report("unmeasured", `the text in ${describe(element.closest("svg"))}`); continue; }
            lines(node, element).forEach((box, line) => {
                const {state} = shows(element, box);
                if (state !== "hidden") texts.push({element, node, box, state, look: style(element), now: () => lines(now, element)[line] ?? box});
            });
        }
    }
    const paragraph = element => ancestors(element).find(e => style(e).display !== "inline") ?? element;
    for (const {element, state} of texts) {
        const block = paragraph(element), look = style(block);
        if (state === "cut" || look.textOverflow !== "clip" && look.overflowX !== "visible" && block.scrollWidth > block.clientWidth) report("clipped", describe(block));
    }

    // Everything at the middle of a box, from the top, after bringing it into view.
    const hits = new CSSStyleSheet(), sheets = [...roots()], places = new Map([[scroller, [scroller.scrollLeft, scroller.scrollTop]]]);
    hits.replaceSync("*, *::before, *::after { pointer-events: auto !important; }");
    for (const root of sheets) root.adoptedStyleSheets = [...root.adoptedStyleSheets, hits];
    function pile(element, box) {
        const look = () => { const {left, right, top, bottom} = box(); return layers(document, (left + right) / 2, (top + bottom) / 2); };
        const first = look();
        if (first.includes(element)) return first;
        bring(element, box, places);
        return look();
    }
    const PICTURES = "img,video,canvas,svg,iframe,object,embed";
    const opaque = element => element.matches(PICTURES) || style(element).backgroundImage !== "none" || colour(style(element).backgroundColor)[3] === 1;

    const order = [...texts].sort((a, b) => a.box.top - b.box.top);
    const crossing = (a, b) => {
        const box = {left: Math.max(a.left, b.left), right: Math.min(a.right, b.right), top: Math.max(a.top, b.top), bottom: Math.min(a.bottom, b.bottom)};
        return box.right - box.left > 2 && box.bottom - box.top > 2 ? box : null;
    };
    order.forEach((one, i) => {
        for (let j = i + 1; j < order.length && order[j].box.top < one.box.bottom; j++) {
            const two = order[j];
            if (one.node === two.node || !crossing(one.box, two.box)) continue;
            const seen = pile(one.element, () => crossing(one.now(), two.now()) ?? one.now()), [a, b] = [seen.indexOf(one.element), seen.indexOf(two.element)].sort((x, y) => x - y);
            // An opaque layer between them hides the lower one, as an open menu does.
            if (a >= 0 && crossing(one.now(), two.now()) && !(a < b && seen.slice(a, b).some(opaque))) report("overlapping", [one, two].map(text => describe(paragraph(text.element))).join(" and "));
        }
    });

    // Every text with its colour and what lies behind it, for the driver to calculate the contrast.
    const modal = [...elements()].find(element => element.matches("dialog:modal"));
    const written = texts.filter(text => !(text.element.matches("textarea")));
    for (const element of elements()) {
        if (!element.matches("textarea,select,input:not([type=hidden],[type=checkbox],[type=radio],[type=range],[type=color],[type=file],[type=image])") || !visible(element) || !kept(element)) continue;
        const value = element.localName === "select" ? element.selectedOptions[0]?.label : element.value;
        if (!words(value || element.placeholder)) continue;
        const now = () => {
            const {left, top} = element.getBoundingClientRect(), look = style(element), x = left + element.clientLeft + parseFloat(look.paddingLeft), y = top + element.clientTop + parseFloat(look.paddingTop);
            return {left: x, top: y, right: Math.max(x + 1, left + element.clientLeft + element.clientWidth - parseFloat(look.paddingRight)),
                bottom: Math.max(y + 1, top + element.clientTop + element.clientHeight - parseFloat(look.paddingBottom))};
        };
        if (shows(parent(element) ?? page, now()).state !== "hidden") written.push({element, now, look: value ? style(element) : getComputedStyle(element, "::placeholder"), hint: !value});
    }
    // Pseudo-elements and inner shadows paint over a background, so only a picture shows the result.
    const pictured = element => element.matches(PICTURES) || style(element).backgroundImage !== "none" || style(element).boxShadow.includes("inset")
        || style(element).backdropFilter !== "none" || ["::before", "::after"].some(name => {
            const look = getComputedStyle(element, name);
            return !["none", "normal"].includes(look.content) && (look.backgroundImage !== "none" || colour(look.backgroundColor)[3] > 0);
        });
    const plain = page.animate([{outlineColor: "Canvas"}, {outlineColor: "Canvas"}], {duration: 1, fill: "both"});
    plain.pause();
    const canvas = [colour(getComputedStyle(page).outlineColor), ...[document.body, page].filter(Boolean).map(e => colour(getComputedStyle(e).backgroundColor))];
    plain.cancel();
    const painted = [document.body, page].some(e => e && style(e).backgroundImage !== "none");
    const contrast = [], known = new Set();
    written.forEach(({element, state, now, look, hint}, number) => {
        if (disabled(element) || [...ancestors(element)].some(e => e.localName === "label" && e.control && disabled(e.control)) || modal && !within(modal, element) || element.closest("[inert]")) return;
        const seen = pile(element, now), at = seen.indexOf(element), what = describe(element);
        const cannot = why => report("unmeasured", `the contrast of ${what}, ${why}`);
        if (at < 0 && state === "cut") return;  // That is said already.
        if (at < 0) return cannot("which could not be brought into view");
        const over = seen.slice(0, at).filter(e => !within(element, e) && !within(e, element));
        if (over.some(opaque)) return;  // Nobody sees it now.
        if (over.some(e => colour(style(e).backgroundColor)[3] > 0)) return cannot("which lies under something half transparent");
        const chain = ancestors(element), under = seen.slice(at), paint = colour(look.webkitTextFillColor || look.color);
        const faded = chain.some(e => Number(style(e).opacity) < 1), size = parseFloat(look.fontSize);
        if (hint) paint[3] *= Number(look.opacity);
        if (chain.some(e => style(e).filter !== "none" || style(e).mixBlendMode !== "normal")) return cannot("which is filtered or blended");
        if (paint[3] === 0 && under.some(e => style(e).backgroundClip === "text" || style(e).webkitBackgroundClip === "text")) return cannot("whose letters are cut out of a picture");
        const solid = under.findIndex(e => !pictured(e) && colour(style(e).backgroundColor)[3] === 1);
        const drawn = (solid < 0 ? under : under.slice(0, solid)).some(pictured) || solid < 0 && painted;
        if (faded && (drawn || under.some(e => !within(e, element) && colour(style(e).backgroundColor)[3] > 0))) return cannot("which is faded over something else");
        const item = {what, paint, large: size >= 24 || size >= 18.66 && Number(look.fontWeight) >= 700};
        if (drawn) {
            const {left, right, top, bottom} = shows(element, now()), x = Math.floor(left + scrollX), y = Math.floor(top + scrollY);
            item.area = [x, y, Math.max(1, Math.ceil(right + scrollX) - x), Math.max(1, Math.ceil(bottom + scrollY) - y)];
        }
        // From the letters outwards: a background, and how much of it all shows.
        else item.layers = [...(faded ? chain : under).map(e => [under.includes(e) ? colour(style(e).backgroundColor) : [0, 0, 0, 0], faded ? Number(style(e).opacity) : 1]),
            ...(colour(style(page).backgroundColor)[3] > 0 ? [] : [[canvas[1], 1]]), [canvas[2] ?? canvas[1], 1], [canvas[0], 1]];
        const key = JSON.stringify(item);
        if (!known.has(key)) { known.add(key); contrast.push({...item, number}); }
    });
    for (const [element, [x, y]] of places) if (element.scrollLeft !== x || element.scrollTop !== y) element.scrollTo({left: x, top: y, behavior: "instant"});
    for (const root of sheets) root.adoptedStyleSheets = root.adoptedStyleSheets.filter(sheet => sheet !== hits);

    if (scroller.scrollWidth > scroller.clientWidth && ![page, document.body].some(e => e && stops(style(e).overflowX))) {
        const out = [...elements()].filter(e => visible(e) && e.getBoundingClientRect().right + scrollX > scroller.clientWidth + 1);
        const inner = out.filter(e => !out.some(other => other !== e && within(e, other)));
        report("sideways", `${scroller.scrollWidth} pixels wide because of ${inner.slice(0, 3).map(describe).join(", ") || "the page"}`);
    }

    // What assistive technology is told.
    const silent = element => ancestors(element).some(e => e.getAttribute("aria-hidden") === "true");
    const content = node => {
        if (node.nodeType === 3) return node.data;
        if (node.nodeType !== 1 || node.getAttribute("aria-hidden") === "true" || !node.checkVisibility()) return "";
        const inside = node.localName === "slot" && node.assignedNodes().length ? node.assignedNodes() : (node.shadowRoot ?? node).childNodes;
        return words(node.getAttribute("aria-label")) || (node.matches("img,area") ? node.alt : node.localName === "svg" ? node.querySelector("title")?.textContent
            : [...inside].map(content).join(" ")) || node.title || "";
    };
    const name = element => {
        const by = words(element.getAttribute("aria-labelledby")).split(" ").map(id => id && element.getRootNode().getElementById?.(id)?.textContent || "").join(" ");
        const labels = [...element.labels ?? []].map(label => [...label.childNodes].filter(node => !within(node, element)).map(content).join(" ")).join(" ");
        const own = element.matches("input[type=submit],input[type=reset]") ? element.value || element.type : element.matches("input[type=button]") ? element.value
            : element.matches("input[type=image]") ? element.alt : element.matches("input,select,textarea,iframe") ? "" : content(element);
        return words(by) || words(element.getAttribute("aria-label")) || words(labels) || words(own) || words(element.title);
    };
    const ROLES = ["button", "link", "checkbox", "switch", "radio", "textbox", "combobox", "searchbox", "slider", "spinbutton", "listbox", "tab", "menuitem",
        "menuitemcheckbox", "menuitemradio", "option", "treeitem"].map(role => `[role=${role}]`);
    const CONTROLS = ["a[href]", "area[href]", "button", "details > summary", "audio[controls]", "video[controls]", FIELDS, ...ROLES].join();
    const usable = element => visible(element) && kept(element) && !element.closest("[inert]") && (!modal || within(modal, element));
    const controls = [...elements()].filter(element => element.matches(CONTROLS) && usable(element));
    for (const element of elements()) {
        if (!kept(element) || !visible(element)) continue;
        const control = controls.includes(element), hidden = silent(element);
        if (control && hidden && element.tabIndex >= 0) report("unnamed", describe(element) + ", which aria-hidden hides");
        else if (!hidden && (control || element.matches("img:not([alt],[role=presentation],[role=none]),[role=img]:not(img[alt]),iframe")) && !name(element))
            report("unnamed", describe(element) + (element.placeholder ? ", which has only a placeholder" : ""));
        if (element.matches("iframe,object,embed")) report("unmeasured", `the page inside ${describe(element)}`);
        if (element.localName === "canvas") report("unmeasured", `what ${describe(element)} draws`);
        if (control && shows(parent(element) ?? page, element.getBoundingClientRect()).state === "cut") report("clipped", describe(element));
    }

    // Targets below 24 by 24 pixels need room around them, unless they stand in a sentence.
    const spots = controls.filter(element => !disabled(element) && shows(parent(element) ?? page, element.getBoundingClientRect()).state !== "hidden").map(element => {
        const boxes = [element, ...element.labels ?? []].filter(visible).map(e => e.getBoundingClientRect());
        const box = boxes.reduce((a, b) => Math.min(a.width, a.height) >= Math.min(b.width, b.height) ? a : b);
        return {element, box, small: Math.min(box.width, box.height) < 23.99, x: box.left + box.width / 2, y: box.top + box.height / 2};
    });
    const sentence = element => style(element).display === "inline" && words(paragraph(element).textContent).length > words(element.textContent).length
        && ![...paragraph(element).childNodes].every(node => node.nodeType !== 3 || !/[\p{L}\p{N}]/u.test(node.data));
    for (const spot of spots) if (spot.small && !sentence(spot.element)) {
        const near = spots.find(other => other !== spot && !within(spot.element, other.element) && !within(other.element, spot.element) && (other.small
            ? Math.hypot(spot.x - other.x, spot.y - other.y) < 24
            : Math.hypot(Math.max(other.box.left - spot.x, 0, spot.x - other.box.right), Math.max(other.box.top - spot.y, 0, spot.y - other.box.bottom)) < 12));
        if (near) report("targets", `${describe(spot.element)} is ${Math.round(spot.box.width)} by ${Math.round(spot.box.height)} pixels, close to ${describe(near.element)}`);
    }

    for (const root of roots()) {
        const ids = new Map();
        for (const element of root.querySelectorAll("[id]")) if (kept(element)) ids.set(element.id, (ids.get(element.id) ?? 0) + 1);
        for (const [id, count] of ids) if (count > 1) report("duplicates", `${count} elements have the ID ${JSON.stringify(id)}`);
    }
    let language;
    try { language = new Intl.DisplayNames("en", {type: "language", fallback: "none"}).of(new Intl.Locale(page.lang).language); } catch { /* It is no language either. */ }
    if (!language) report("language", page.lang ? `${JSON.stringify(page.lang)} is no language` : "the page names no language");
    if (!words(document.title)) report("title", "the page has no title");

    // For the driver, which presses Tab and takes the pictures.
    const wanted = controls.filter(element => !disabled(element)), met = new Set();
    const labels = [...elements()].filter(e => e.localName === "label" && e.control && !disabled(e.control) && !visible(e.control));
    const mouse = [...elements()].filter(e => usable(e) && !e.matches(CONTROLS + ",[tabindex],html,body") && !e.closest(CONTROLS + ",[tabindex]:not([tabindex='-1'])")
        && ![...e.querySelectorAll(CONTROLS + ",[tabindex]")].some(visible) && (labels.includes(e) || !e.closest("label") && (e.hasAttribute("onclick")
        || style(e).cursor === "pointer" && style(parent(e) ?? page).cursor !== "pointer")));
    // One Tab stop leads to all of these. The arrow keys do the rest.
    const GROUPS = "[role=tablist],[role=menu],[role=menubar],[role=listbox],[role=tree],[role=radiogroup],[role=toolbar],[role=grid],[role=treegrid]";
    const reached = element => ancestors(element).some(e => met.has(e)) || [...met].some(other => element.type === "radio" && other.type === "radio"
        ? other.name === element.name && other.form === element.form && other.getRootNode() === element.getRootNode()
        : element.closest(GROUPS) && other.closest(GROUPS) === element.closest(GROUPS));
    const rest = async () => {
        await frame();
        for (const animation of document.getAnimations())
            if (animation.playState === "running" && Number.isFinite(animation.effect?.getComputedTiming().endTime)) animation.finish();
        await frame();
    };
    // Moving the focus only to take a picture must not look to the page as if the person had left the field.
    const quietly = act => {
        const events = ["focus", "blur", "focusin", "focusout", "change"], stop = event => event.stopImmediatePropagation();
        for (const kind of events) addEventListener(kind, stop, true);
        try { act(); } finally { for (const kind of events) removeEventListener(kind, stop, true); }
    };
    let last;
    const [across, down] = [scroller.scrollLeft, scroller.scrollTop], selection = getSelection(), range = selection.rangeCount ? selection.getRangeAt(0) : null;
    rf.audit = {
        ink(number) {
            const clear = {color: "transparent", webkitTextFillColor: "transparent"}, change = written[number].element.animate([clear, clear], {duration: 1, fill: "both"});
            change.pause();
            rf.audit.dry = () => change.cancel();
        },
        async at() {
            await rest();
            last = focused();
            if (!last || last === document.body || last === page) {
                // Firefox goes on from what is in sight.
                scroller.scrollTo({left: 0, top: 0, behavior: "instant"});
                return null;
            }
            const again = met.has(last), {left, top, width, height} = last.getBoundingClientRect(), x = Math.max(0, Math.floor(left + scrollX - 8)), y = Math.max(0, Math.floor(top + scrollY - 8));
            met.add(last);
            return {what: describe(last), again, frame: last.localName === "iframe", clear: !kept(last) || !last.readOnly && carets.get(last) === true,
                areas: [[x, y, Math.ceil(width) + 16, Math.ceil(height) + 16], [Math.floor(scrollX), Math.floor(scrollY), innerWidth, innerHeight]]};
        },
        async blur() { quietly(() => last.blur()); await rest(); },
        async focus() { quietly(() => last.focus({preventScroll: true, focusVisible: true})); await rest(); },
        start() {
            focused()?.blur();
            scroller.scrollTo({left: 0, top: 0, behavior: "instant"});
            // Tab goes on from the selection.
            if (document.body) selection.collapse(document.body, 0);
            return wanted.length;
        },
        end() {
            focused()?.blur();
            selection.removeAllRanges();
            if (range) selection.addRange(range);
            scroller.scrollTo({left: across, top: down, behavior: "instant"});
        },
        missed: () => [...wanted.filter(element => !reached(element)).map(describe), ...mouse.map(element => describe(element) + ", which only a mouse can click")]
    };
    return {...found, contrast};
}
