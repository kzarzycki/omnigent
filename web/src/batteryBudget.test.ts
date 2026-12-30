/// <reference types="node" />
// Holds the web app to docs/mobile-battery.md: a new timer or animation loop fails here until
// it pauses while hidden, or is listed below with the reason it may run.
import { globSync, readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

import { type BatteryUses, batteryUses } from "@/test/batteryGuard";

type Reviewed = Partial<BatteryUses> & { why: string };

// Paths are relative to web/src. Lower a count, or drop its line, when a use goes.
const REVIEWED: Record<string, Reviewed> = {
  // The helpers everything else should use.
  "lib/visibleClock.ts": { intervals: 1, why: "stops while hidden" },
  "lib/visibleInterval.ts": { intervals: 1, why: "stops while hidden, by the server's policy" },
  "lib/queryBackgroundTasks.ts": {
    intervals: 1,
    why: "React Query polls, which skip while hidden",
  },

  // Intervals that end by themselves, or do nothing while hidden.
  "canvas/canvasSessions.ts": { intervals: 1, why: "skips its refresh while hidden" },
  "projectHome/FactoryTicketCardStatus.tsx": { intervals: 1, why: "does nothing while hidden" },
  "canvas/legacyPullRequests.ts": { intervals: 1, why: "slow refresh on an open canvas only" },
  "lib/sessionKeepalive.ts": { intervals: 1, why: "15 min, and does nothing while hidden" },
  "lib/sharedSessionUpdates.ts": { intervals: 1, why: "30 s, only while tabs share a socket" },
  "store/sandboxResume.ts": { intervals: 1, why: "5 s, only while a sandbox resumes" },
  "lib/mcpRegistry.ts": { intervals: 1, why: "only while a sign-in window is open, 5 min at most" },
  "components/RateLimitBanner.tsx": { intervals: 1, why: "only while rate limited" },
  "shell/rateLimitedCreate.tsx": { intervals: 1, why: "only until a refused create is retried" },
  "pages/settings/HarnessFixDialog.tsx": {
    intervals: 1,
    why: "only while a sign-in code is shown",
  },
  "pages/onboarding/SetupTerminalStep.tsx": { intervals: 1, why: "only while setup runs" },
  "pages/onboarding/mockSetup.ts": { intervals: 2, why: "development mock" },
  "components/BrowserPane/agentTools/OpenElsewhereHint.tsx": {
    intervals: 1,
    why: "does nothing while hidden",
  },
  "shell/newSessionHome/useHomeAvatarSwaps.ts": {
    intervals: 1,
    frameLoops: 1,
    why: "stops while hidden or off screen; each swap's frames end",
  },

  // Frame loops with an end: a few tries, or a short deadline.
  "components/chat/Transcript.tsx": { frameLoops: 1, why: "scroll restore, until a deadline" },
  "components/chat/chatBubbleParts.tsx": { frameLoops: 1, why: "a few tries" },
  "components/diff-review/DiffReview.tsx": { frameLoops: 5, why: "a few tries, or a deadline" },
  "hooks/useUserMessageNav.ts": { frameLoops: 1, why: "one more try, once the row mounts" },
  "shell/codeMirror/wrappedHeightEstimate.ts": {
    frameLoops: 1,
    why: "until the width holds for a few frames",
  },
  "shell/PullRequestChangesTab.tsx": { frameLoops: 2, why: "until the target renders" },
  "shell/PullRequestFileSection.tsx": { frameLoops: 1, why: "a few tries" },
  "shell/TasksPanel.tsx": { frameLoops: 1, why: "a few tries" },
  "shell/WorkspaceFolderTree.tsx": { frameLoops: 1, why: "a few tries" },
  "shell/WorkspacePanel.tsx": { frameLoops: 1, why: "a few tries" },
  "shell/fileTree/FilesTree.tsx": { frameLoops: 1, why: "a few tries" },
  "shell/htmlCommentBridgeRuntime.js": { frameLoops: 1, why: "scroll restore, until a deadline" },
  "shell/settingsSearch/settingsSearchFocus.ts": { frameLoops: 1, why: "until focus lands" },
  "shell/sidebarReveal.ts": { frameLoops: 1, why: "until a deadline" },
  "shell/useScrollRestore.ts": { frameLoops: 1, why: "until a deadline" },
  "shell/workspaceTabs/placeViews/FilesPageTree.tsx": { frameLoops: 1, why: "a few tries" },
  "store/fileFinder.ts": { frameLoops: 1, why: "a few tries" },

  // Frame loops that run as long as their view does. Browsers stop them while hidden.
  "components/BrowserPane/BrowserPane.tsx": {
    frameLoops: 2,
    why: "desktop app only: follows the embedded page's position",
  },
  "components/ComposerMicButton.tsx": { frameLoops: 1, why: "only while recording" },
  "components/pixelAvatars/motion.ts": { frameLoops: 1, why: "only while an avatar is on screen" },
  "components/ui/glass-surface/GlassSurface.jsx": {
    frameLoops: 1,
    why: "only with refraction on, which the app never sets",
  },
  "shell/ModelViewer.tsx": { frameLoops: 1, why: "known gap: redraws an idle 3D model" },
  "shell/newSessionHome/HomeAvatarMarquee.tsx": {
    frameLoops: 1,
    why: "known gap: the home page's moving avatars",
  },
};

const GUIDE = "see docs/mobile-battery.md";

function appSources(): string[] {
  return globSync("src/**/*.{ts,tsx,js,jsx}")
    .map((path) => path.replaceAll("\\", "/").replace(/^src\//, ""))
    .filter((path) => !/\.(test|stories|testHarness)\.|^test\/|^test-setup|^gen\//.test(path))
    .sort();
}

/** What differs between the source's uses and the reviewed ones, as lines a person can act on. */
function violations(found: Record<string, BatteryUses>, reviewed: Record<string, Reviewed>) {
  const lines: string[] = [];
  for (const path of new Set([...Object.keys(found), ...Object.keys(reviewed)])) {
    for (const kind of ["intervals", "frameLoops", "backgroundPolls"] as const) {
      const uses = found[path]?.[kind] ?? 0;
      const allowed = reviewed[path]?.[kind] ?? 0;
      if (uses > allowed) lines.push(`${path}: ${uses} ${kind}, ${allowed} reviewed; ${GUIDE}`);
      if (uses < allowed) lines.push(`${path}: ${uses} ${kind}, so lower its reviewed ${allowed}`);
    }
  }
  return lines;
}

describe("mobile battery budget", () => {
  it("runs no unreviewed timer, animation loop or background poll", () => {
    const paths = appSources();
    // A glob that stopped matching would pass everything.
    expect(paths.length).toBeGreaterThan(1000);
    const found = Object.fromEntries(
      paths.map((path) => [path, batteryUses(path, readFileSync(`src/${path}`, "utf8"))]),
    );
    expect(violations(found, REVIEWED)).toEqual([]);
  });

  it.each([
    ["a bare interval", "setInterval(tick, 1000);", { intervals: 1 }],
    ["a window interval", "window.setInterval(() => tick(), 1000);", { intervals: 1 }],
    [
      "a loop by name",
      "const tick = () => { raf = requestAnimationFrame(tick); };",
      { frameLoops: 1 },
    ],
    [
      "a loop through an inline callback",
      "function tick() { window.requestAnimationFrame(() => tick()); }",
      { frameLoops: 1 },
    ],
    [
      "a loop in a method",
      "class A { draw() { requestAnimationFrame(this.draw); } }",
      { frameLoops: 1 },
    ],
    [
      "a memoized loop",
      "const tick = useCallback(() => { requestAnimationFrame(tick); }, []);",
      { frameLoops: 1 },
    ],
    [
      "a poll that runs while hidden",
      "useQuery({ refetchIntervalInBackground: true });",
      { backgroundPolls: 1 },
    ],
  ])("catches %s", (_case, source, uses) => {
    const found = batteryUses("sample.ts", source);
    expect(found).toEqual({ intervals: 0, frameLoops: 0, backgroundPolls: 0, ...uses });
    expect(violations({ "sample.ts": found }, {})).toHaveLength(1);
  });

  it.each([
    ["one frame", "const go = () => { requestAnimationFrame(() => focus()); };"],
    ["a clock that stops while hidden", "startVisibleClock(tick, 1000);"],
    ["a poll that skips while hidden", "useQuery({ refetchIntervalInBackground: false });"],
    ["a mention in a comment or string", '// setInterval(tick)\nconst s = "setInterval(tick)";'],
  ])("allows %s", (_case, source) => {
    expect(violations({ "sample.ts": batteryUses("sample.ts", source) }, {})).toEqual([]);
  });

  it("asks for a reviewed use that is gone to be dropped", () => {
    expect(violations({}, { "gone.ts": { intervals: 1, why: "was here" } })).toHaveLength(1);
  });
});
