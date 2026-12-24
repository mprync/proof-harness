# Test what a person does in a browser

Browser steps are steps of a [scenario](scenarios.md). They drive the Google Chrome, Microsoft Edge, Chromium or Firefox that is already installed, without a driver or a package, and work beside database reads, services, files, the clock and sequences.

```json
{"steps": [
  {"browser": "open", "path": "/pay"},
  {"browser": "fill", "label": "Amount", "value": "$0"},
  {"browser": "click", "role": "button", "name": "Pay", "answers": {"POST /payments": 201}},
  {"browser": "see", "role": "status", "take": ["text"]},
  {"read": "SELECT count(*), sum(cents) FROM payments"}
]}
```

Try the [payment example](../examples/payments/README.md#browser), in which two people edit one payment, or the [gate's own case](../benchmark/cases/browser/). Both run in Chrome and Firefox. Every run uses a new temporary profile without a window. Your own browser, its profile and its windows are never touched. One browser serves all cases, and each case gets a private window without cookies, storage or history.

A case takes a good part of a second, so give a page few rows and cover the amounts below it, through [HTTP](scenarios.md) or a function. With `"reuse": true` a proof also [repeats rows in another order](proofs.md#catch-answers-that-depend-on-earlier-calls), at least 64 more cases. Without it, the application starts again for each row and each row runs once.

## What is an error

A page does more than a step looks at. All of this is an error unless the step that causes it says so:

| The page | The step that expects it |
| --- | --- |
| Throws an uncaught script error | `"throws": "words of the message"` |
| Gets an answer of 400 or more, or none | `"answers": {"POST /pay": 409}` |
| Opens a dialog | `"dialog": "accept"`, `"dismiss"` or `{"answer": "text"}` |
| Opens another page | `"opens": "receipt"`. Later steps use it with `"tab": "receipt"` |
| Downloads a file | `"download": "report.pdf"`, its name in the case's private folder |
| Asks for an address that is neither the application's nor a declared service's | Nothing. The request never leaves the browser |
| Sends anything but a `GET`, `HEAD` or `OPTIONS` that no step caused | None. The setting `"later": ["POST /alive"]` allows it for the whole scenario |

An error that the page only logs, with `console.error` or a failed `console.assert`, is no error here, because pages also log what they handle well. The result has `notes` with the first three such messages, and a project does not store that pass. If the message belongs to a step, name it there with `throws`: then it must be logged and there is no note.

`answers` lists the exact answers to a request while the step runs, so `201` finds a form that sends twice. Give a list, such as `[503, 201]`, when the page repeats it. Write `SERVICE:/path` for a request to a declared service.

Nothing waits for a fixed time. A step first waits until its element can be used, then until the page has finished the requests, navigations and short timers it started, at most `within` seconds, 5 by default. An animation or transition that ends, such as a progress bar of a minute, is moved to its end and not waited for. A step that takes longer than `within` is an error that names the cause, such as a script that keeps the page busy.

## After the last step

What `see` read must still be there an hour later, and `look` must still draw the same picture. So a receipt that turns into a failure after ten minutes is an error, and so is a second payment that the page sends by itself. Nobody waits for that hour. When the steps are done, Proof Harness moves the timers of every page one hour forward, in the order in which they fall due, waits for each request they send, moves [the application's own](scenarios.md#after-the-last-observation) and then the pages once more.

- `"passing": true` in a `see` or `look` says that what it shows may go again, such as a message that disappears after four seconds. A later step that changes something also ends the wait for what was seen before it. One that only reads, such as `{"http": "GET /paid"}`, does not.
- `"late"` in the scenario sets another time for both, and 0 none.
- A page that does nothing later costs up to 0.1 seconds for this. One that asks the application every five seconds costs 2 to 3 seconds. A shorter `late` costs less.

Moved are timers, `requestAnimationFrame`, idle callbacks, `scheduler.postTask`, `AbortSignal.timeout`, `Atomics.waitAsync`, `<meta http-equiv="refresh">`, animations and transitions with their events, and the timers of frames and of workers in Chrome. Pages, frames and workers go on together, so one can answer another. Chrome then moves its own clock by the same time once more, which finds what is not in this list, such as a `Refresh` header.

The result has `notes` when something could not be moved. It then says `sampled` instead of `exhaustive`, and a project does not store that pass:

- A page holds a WebSocket. It is moved, but closed before the application's own hour, so what the application would send through it later is not seen.
- A page waits to open a stream of server-sent events again, plays sound or video, or keeps sending messages to itself.
- A page still draws after 1,000 frames. What it does later after counting frames is not seen.
- A worker in Firefox or in an old version of Chrome. Its timers keep real time. So does a page with a `Refresh` header in Firefox.
- A page used a cookie that expires within the hour. The browser deletes cookies by its own clock.
- A page sets more than 100,000 timers in the hour. The end of an animation counts as 100.
- Pages, frames and workers that work side by side take more than 2,000 turns in the hour. Each then goes on by itself.
- A page kept Chrome's own clock from moving.

An `audit` is not repeated.

## Steps

| Step | Fields | What it does |
| --- | --- | --- |
| `open` | `path`, optional `host` such as `shop.localhost`, optional `site`, a declared service | Goes to a page. A new name in `tab` opens it beside the others, with the same cookies |
| `click` | an element, `times` for a double click | Clicks its middle with the mouse |
| `hover` | an element | Moves the mouse over it |
| `fill` | an element, `value` | Replaces the text by typing, or sets a date, time, colour or range |
| `press` | `key`, such as `Enter`, `Shift+Tab` or `Control+a`, optional element | Presses a key |
| `select` | an element, `value`, a label or value, or a list of them | Chooses options of a `select` element |
| `upload` | an element, `files` | Chooses files of the case's [private folder](scenarios.md#run-programs-and-read-files) |
| `back`, `forward`, `reload` | | As the browser's buttons |
| `look` | `as`, an optional element, `without`, `allow` | [Compares a picture](#compare-the-appearance) with the approved one |
| `see` | an optional element, `take`, `until`, `error` | Observes without changing anything |

**Elements.** Give exactly one of these. An element that matches twice, or not at all by the deadline, is an error.

- `role`, usually with `name`: what assistive technology is told, such as `"role": "button", "name": "Pay"`. Prefer it, because it also proves that the name exists.
- `label`: the label of a field.
- `text`: the innermost element that shows exactly this text.
- `test`: its `data-testid`.
- `css`: a selector.

`"in": {"role": "row", "name": "Invoice 7"}` looks only inside another element and `"frame": {"css": "#card"}` inside a frame. Open shadow roots are searched as well. An element that is hidden, disabled, moving or covered by another one cannot be clicked, as for a person.

**Observations.**

- An element: `text`, `spoken`, `value`, `checked`, `enabled`, `focused`, `visible`, `@attribute`. For all matches: `count` and `texts`.
- `text` holds [what a person can see](#what-a-person-can-see). `spoken` also holds what is there for a screen reader only.
- The page, from any step: `address`, `title`, `text`, `cookie:NAME` for its value and `cookie:NAME/secure`, `/httpOnly`, `/sameSite`, `/domain`, `/path` or `/expires` for the rest. From the step that caused them: `dialog`, its message, and `download`, the name the application gave the file.
- `?` in front gives `null` for what is absent. `until` and `error` work as in [other steps](scenarios.md#wait-for-a-result), and `"id": "receipt"` lets a later step write `"@receipt/text"`.

### What a person can see

`visible`, `text` and `texts` are about a person who looks at the page and may scroll. Proof Harness decides it by drawing: it takes a picture of the place, one in which only the ink of the text is clear, and one more as before. What makes no difference cannot be seen, whatever the reason: a cover, a filter, a mask, clear ink, ink in the colour of what is under it, a place outside the page or a scale of nearly nothing. It gives `false` and an empty text. A text further down the page or in a box with scroll bars is scrolled to and drawn there.

These numbers are fixed:

- A pixel differs if its light changes by a ratio of 1.3 or more, as WCAG counts contrast, or if its red, green or blue changes by 96 of 255 or more.
- A line of text is seen if enough of its pixels differ: for each letter or digit 2% of the square of the font's size, for any other sign 0.5%, and at least 2 pixels for each.
- With three letters or digits or more, the pixels lie in at least 3 rows and 3 columns, and in a quarter of the height of the line.
- A pixel of a letter counts only near an edge, where the difference falls to a quarter within a twelfth of the font's size, and at least 2 pixels. So a text blurred by more than about an eighth of its size is not seen.
- Anything else, such as a picture, a field or a coloured box, is seen if 4 pixels differ. The box around a text that nobody can see does not count.

The page's own scripts wait during the pictures. An animation without an end is drawn half through its round and, if nothing shows there, at nine more points, a tenth of the round apart. A place that still changes in 10 tries is an error. One element costs 10 to 40 milliseconds, and a whole page of 600 texts over ten windows half a second. A place that still looks as before costs a third, because only its first picture is taken again.

What a style writes with `::before` and `::after` is part of the text. The signs of an icon font are not, but they make an element visible. Open shadow roots are part of the text around them.

Limits, of which the first four are also in the `notes` of the result, which then says `sampled`:

- If some lines of a text can be seen and others cannot, all of it is read.
- Firefox leaves `backdrop-filter` out of its pictures. A text under such a pane is read as if the pane did nothing.
- The number that a style counts with `counter()` is not read. Nor are the bullets and numbers of a list, and these are not in the notes.
- What a style writes more than half a window away from its element is not looked for.
- A line that is cut, but shows enough, is read as a whole. An [audit](#check-that-everybody-can-read-and-use-a-page) finds it. Whether letters are large or strong enough to read well is also the audit's part.
- The choices of a `select` are not part of the text around it. Read the `select` itself, which gives what is chosen.

## Compare the appearance

```json
{"browser": "look", "as": ["pay-", "$0"], "without": [{"css": "time"}]}
```

`look` draws the whole page, or one element if you name one, and observes `same`: whether every pixel equals the picture that a person approved. The rule says `out same = true`.

It also draws what a person must scroll to inside a box, such as the end of a long list or the last columns of a wide table. Proof Harness scrolls the box, puts it back, and shows each part below the page, with grey between them. The page is not told that it was scrolled.

1. The first run is an error, because no picture is approved. It names the picture that it drew.
2. `./ph prove --approve ...` saves every new or changed picture in `pictures/` beside the scenario. Such a run never passes.
3. Look at the pictures, commit them and prove again.

A picture that differs is saved in `.proof-harness/pictures/`, with a second one that shows the approved picture, the new one and every difference in red. The message says how many pixels differ and where.

- `without` leaves elements out, such as a clock. Their space stays. `allow` is a number of pixels that may differ, 0 by default, and `take` may also read `pixels`.
- The name of a file holds the browser, system and size of the window, because each draws letters differently. The file itself also holds the browser's version, and a difference names both versions. Approve the pictures again after a browser update that changed them.
- Animations are shown at their start and the caret is hidden. A page that never looks the same twice is an error. So is a list that goes on loading more while it is scrolled: leave it out.
- One look takes 100 pictures at most. A list that needs more is an error. Look at an element, or leave the list out.
- What must be scrolled to inside a frame is not drawn, and `notes` in the result say so. A list that makes its rows only when it is scrolled shows empty places there.

## Check that everybody can read and use a page

```json
{"browser": "audit", "widths": [360, 1280]}
```

`audit` lists what a person could not read, reach or be told about, at each width. The rule says `out problems = []`. A problem names its kind, the element and the width: `contrast: p.note "You can change this later." has 3.03 instead of 4.5, #949494 on #ffffff, at 360 and 1280 pixels`. The limits are those of WCAG 2.2, level AA. Try the [gate's own case](../benchmark/cases/audit/).

| Kind | What it finds |
| --- | --- |
| `clipped` | Text or a control that is cut off, lost beyond an edge or shortened with dots |
| `overlapping` | Text that lies on other text |
| `sideways` | A page that must be scrolled sideways, and because of what |
| `contrast` | Text below 4.5 to 1, or 3 to 1 if it is large. Over a picture or gradient, every pixel counts |
| `unnamed` | A field, button, link, picture or frame without a name. A placeholder is no name |
| `targets` | Something to click below 24 by 24 pixels without room around it |
| `keyboard` | A control that Tab does not reach, that only a mouse can use or that keeps the keyboard |
| `focus` | A control that looks the same with the keyboard on it |
| `duplicates`, `language`, `title` | An ID used twice, a page without a language or without a title |

- `take` reads `problems` by default, or single kinds such as `["contrast", "keyboard"]`. `without` leaves elements out.
- What cannot be measured is an error, never a pass: the page inside a frame, a canvas, text in an SVG drawing, and text that is filtered or lies under something half transparent. Take `unmeasured` to list these instead.
- The audit really presses Tab through the page, so a page that reacts when a field is left will react. Afterwards the size and place of the page are as before.
- Text that is hidden in the usual ways, off the left edge or in a box of one pixel, is not a problem. Text under an opaque box is taken to be under a menu.
- One control of a group, such as radio buttons, tabs, a menu or a toolbar, stands for all, because the arrow keys do the rest. A click that only a script knows about shows by its pointer cursor or not at all. Shadows and outlines of letters are not measured, nor is how strongly the focus shows.

An empty list means that none of these problems is there. Whether people find a page clear or pleasant remains a human judgement.

## Settings

```json
"browser": {"name": "$in.0", "size": [390, 844], "host": "shop.localhost", "sites": {"https://fonts.example": "fonts"}}
```

`name` is `chrome` (the default), `edge`, `chromium` or `firefox`, and may be an input, so one rule covers several browsers. `size` is that of the page, 1280 by 720 by default. `sites` lets a declared [service](scenarios.md#play-another-service) stand in for another site. A name that ends in `.localhost` reaches the application, which is how to test cookies with a `Domain` and requests between sites: `open` a page of a service with `site`, and see whether the application still knows the person.

With `clock`, the page's `Date` shows the case's time as well, and every timer waits until a step moves the clock on, except those of half a second or less that a step causes. `performance.now`, the time that an animation frame is given and animations move too. A `Refresh` header, sound and video keep real time.

## Limits

- Tested with Chrome and Firefox on macOS and with Chromium and Firefox on Linux. Edge uses the same code as Chrome. Safari has no interface that keeps its windows and data private.
- A page that never stops asking, for example by long polling, cannot settle and is an error. Server-sent events and WebSockets are fine.
- WebRTC finds no other computer, because its connections cannot be followed.
- All pages of a case belong to one person. For two people with their own cookies, open the application under two names, such as `anna.localhost` and `ben.localhost`.
- Closed shadow roots cannot be searched, and their text is not read.
- Service workers and shared workers are an error in Firefox, which does not report their requests.
- An application that expects an answer to a WebSocket ping within its own time can give up during a clock step, because the page answers in real time. Firefox and older versions of Chrome cannot show the clock to a worker, which is an error.
- Going back in Firefox loads the page again instead of restoring it from memory.
