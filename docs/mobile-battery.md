# Mobile battery budget

What Omnigent may do on a phone when nobody is looking at it, and while nothing
is happening on screen. The app should never be a reason to charge a phone.

A phone saves power by letting its radio, processor and screen rest. A timer, a
retry or a redraw every few seconds is enough to stop that, however small each
one is.

## Rules

| When | Rule | Checked by |
| --- | --- | --- |
| The page is hidden | No polls. | `web/src/batteryBudget.test.ts` rejects a poll that opts in to running while hidden |
| The page is hidden | No clocks or animation frames. | `web/src/lib/visibleClock.test.ts`, `web/src/batteryBudget.test.ts` |
| The page is hidden for 30 seconds | The chat stream closes. | `web/src/lib/presenceIdle.test.ts` |
| The page is hidden for 30 seconds | The session-updates socket carries only what can notify, or closes where the page can't notify. | `web/src/lib/backgroundFeed.test.ts`, `web/src/lib/sessionUpdatesSocket.test.ts` |
| The page is hidden for 30 seconds | The terminal detaches. | `web/src/components/blocks/TerminalView.test.tsx` |
| A connection drops | Retries back off to a limit, with jitter. | `web/src/lib/reconnectBackoff.test.ts`, `web/src/components/blocks/TerminalView.test.tsx` |
| The page is hidden or the device is offline | Retries wait 45 to 60 seconds, or for the return. | `web/src/lib/reconnectBackoff.test.ts`, `web/src/components/blocks/TerminalView.test.tsx` |
| The page is on screen but idle | No animation-frame loop and no unreviewed timer. | `web/src/batteryBudget.test.ts` |
| An agent is working | Its indicators don't repaint on every frame. | `web/src/mobileMotion.test.ts` |
| A terminal is off screen | It is not attached. | `web/src/pages/ChatPage.test.ts` |

The rules for hidden terminals, the session-updates socket and working
indicators apply to phones and tablets. A desktop keeps its warm terminals, live
socket and animations.

## Adding a timer or an animation

- **A label that shows passing time:** `startVisibleClock` in
  `web/src/lib/visibleClock.ts`. It stops while the page is hidden and catches up
  on return.
- **A poll:** React Query's `refetchInterval`, which skips while the page is
  hidden. Outside a query, `startVisibleInterval` in
  `web/src/lib/visibleInterval.ts`.
- **A retry:** `nextReconnectDelay` or `awaitReconnectDelay` in
  `web/src/lib/reconnectBackoff.ts`.
- **An animation:** animate `transform` or `opacity` on an HTML element, not on
  part of an `svg`. Anything else repaints on every frame.

`batteryBudget.test.ts` fails on a new `setInterval` or self-repeating animation
frame. If yours has to stay, add it to the list there with the reason it is safe:
what ends it, or what stops it while hidden.

## Limits of the check

The check reads source code. It can't see:

- `setTimeout` chains, which are common and usually end by themselves;
- code inside the templates that spaces run in their own frames;
- CSS animations;
- how much battery any of this uses. That needs a phone: Settings, Battery, then
  the app's foreground and background share.

## Known gaps

- The 3D model viewer redraws an idle model on every frame
  (`web/src/shell/ModelViewer.tsx`).
- The home page's row of avatars moves for as long as it is on screen
  (`web/src/shell/newSessionHome/HomeAvatarMarquee.tsx`).
- Many one-off loading spinners still animate the icon itself.
