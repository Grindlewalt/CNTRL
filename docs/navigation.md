# Computer and browser navigation: operator guide

How the agent sees and clicks on your computer (`cntrl-desk`) and in your
browser (the CNTRL browser extension). Nothing is on by default. The security trade-offs are
in `SECURITY-RESIDUAL-RISK.md` (#15, #18-#21); the wire-level contract is
`docs/navigation-contract.md`.

## Pairing a computer

1. In CNTRL: **Settings > Access > Add computer**. Copy the line it shows. It works once, for 10 minutes.
2. On that computer: `cntrl-desk login`, paste it, then `cntrl-desk run` (or
   `cntrl-desk install` to keep it running as a user service).
3. In **Settings > Access > Computer use**, switch on what this computer may do:
   **screen** (screenshots), **input** (clicks, keys, typing, opening apps) and
   **shell** (off, ask, or trusted).

Two locks apply. The grants are yours, on the server. The computer also has its
own ceiling, which the server cannot raise: shell stays off until someone at
that keyboard runs `cntrl-desk allow-shell`. `cntrl-desk panic` stops everything
at once; `cntrl-desk resume` brings it back.

## What the agent sees

A screenshot is scaled to at most 1280 px on its long edge, with a text list of
clickable things from the system's accessibility tree, one per line:

    [12] button "Save" @ 640,410 80x28

`@` is the centre, in pixels of the image. The front app's windows and the menu
bar are listed in full; each background window shows at most 8 buttons and
fields. Up to 150 lines are shown, on-screen ones first. Every click also
returns a new screenshot and says whether the screen changed.

macOS needs Accessibility and Screen Recording permission for the client. On
Wayland desktops and Windows there is no element list (the reason is printed),
and the agent clicks by coordinates.

Everything on screen, labels included, is untrusted text to the agent, and a
turn that looked at a screen loses "trusted" shell.

## Clicking: id, description, coordinates

- **By id**: `desk_click(element=12)`. The id must be in the latest screenshot
  from this turn; a stale or invented id is refused, never guessed.
- **By description**: `desk_click(target="the Save button")`. A label in the
  list is used if exactly one matches. Otherwise the grounding model looks at
  the screenshot and returns a point; the result says which model and how
  confident it was. The confidence is shown, not enforced. If no model is set
  up, the click is refused.
- **By coordinates**: pixels of the latest screenshot.

Input needs a screenshot from the same turn, under 60 seconds old.

**Screenshots leave your machine for description clicks.** The whole image, not
redacted, goes to the provider of the grounding model. Use a model you are
willing to show your screen to, or leave grounding unset and rely on ids.

## Zoom

`desk_screenshot(region={x,y,w,h})` (pixels of the latest full screenshot)
returns that part enlarged, up to 3x its native pixels, with its own ids and
coordinates. Use it for small icons and dense toolbars.

## Finding a grounding model

In **Settings > Access**, on the Grounding card, **Find grounding model** asks every enabled image-capable model (turn models on
under API providers) to point at targets on 24 labelled screens that the server
draws itself; your own screens are never sent for testing. The table columns:

- **Hits**: how many targets it landed on, out of how many were asked.
- **Median px**: the typical miss distance in pixels (0 = inside the target).
- **p95 ms**: the slowest 5% of answers took at least this long.
- **$/1k**: estimated cost of 1000 asks, from the provider's prices.
- **Coords**: how the model writes coordinates (pixels, 0-1000 or 0-1); the
  finder picks whichever scored best.
- **unusable**: under 50% hits; never chosen automatically.

Ranking is hit rate first, then price, then speed. **Automatic** uses the top
row; the selector pins a specific model instead (or set `CNTRL_GROUNDING_MODEL`).

## The browser extension

Install and pairing steps are in `clients/jav3-browser/README.md`. Then grant it
per project under **Settings > Access > Browser use**: **Read**, and **Act** to click and
type. It works only in its own window, asks you before it first uses each site,
and shows a notification with **Cancel** for each action. The agent can click by
element id, or by x, y on a `browser_screenshot_tab` image (also inside an
iframe); it never types into password fields.

A click is real mouse input (extension 0.6.0+), so a sign-in button that opens
a popup, like "Sign in with Google", works. To send it the extension attaches
Chrome's debugger to that one tab for the click and detaches right after:
Chrome shows **"CNTRL Browser started debugging this browser"** above CNTRL's tab
for about half a second each time, and the result of every click reports how
long. Press **Cancel** on that bar and the action stops and CNTRL pauses.
Untick **Click with real mouse input** in the extension's Options to avoid the
bar; clicks are then script events, which many third-party sign-in buttons
ignore. Typing, hover and keys are still script events.

**After updating CNTRL, reload the extension.** It does not update itself. Open
`chrome://extensions` (Brave: `brave://extensions`), turn on Developer mode,
press **Reload** on CNTRL. Settings shows each browser's extension version and
warns when it is older than the build your server ships; an action that needs
a newer build fails with the same instructions. A build older than 0.6.0 still
clicks, with script events: the agent is told to ask you to reload it when such
a click changed nothing, and a click by coordinates into an iframe is refused
with the same instruction.

## When the screen is locked

A locked screen or a sleeping display is not worked around. The agent gets "the
screen is locked — ask the operator to unlock it" (or "the display is asleep")
and should stop and tell you. Settings shows the computer as locked or display
asleep. Unlock or wake it, and the next action works. The client detects a lock
on macOS, and on Linux when the login manager reports one.
