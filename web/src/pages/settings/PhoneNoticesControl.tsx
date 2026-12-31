import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import {
  type PhonePushTest,
  phoneLink,
  sendPhonePushTest,
  turnOffPhonePush,
  turnOnPhonePush,
  usePhonePush,
} from "@/lib/phonePush";
import { PHONE_NOTICES_ENTRY } from "./search/catalog/general";
import { SettingsEntryLabel, SettingsItem } from "./search/SettingsItem";
import { settingsControlProps } from "./search/settingsControl";

type Test = "none" | PhonePushTest | "arrived" | "missing" | "failed";

const TROUBLE = {
  failing: ["The server couldn't reach ntfy the last time", "Send a test notice to try again."],
  stopped: ["The server stopped sending notices", "Send a test notice to turn them on again."],
};

/** Turns on notices through ntfy, but only once the user has seen one arrive. */
export function PhoneNoticesControl() {
  const { state, topicLink } = usePhonePush();
  const [settingUp, setSettingUp] = useState(false);
  const [test, setTest] = useState<Test>("none");
  const [busy, setBusy] = useState(false);
  if (state === "unavailable") return null;

  const relied = state !== "off";
  // A mobile browser doesn't let a page show notifications, so only the app can stand in.
  const appStandsIn = phoneLink() === "app";

  async function run(action: () => Promise<Test>): Promise<void> {
    setBusy(true);
    try {
      setTest(await action());
    } catch {
      setTest("failed");
    } finally {
      setBusy(false);
    }
  }

  const toggle = (next: boolean) => {
    setTest("none");
    if (next || !relied) setSettingUp(next);
    else void run(async () => ((await turnOffPhonePush()) ? "none" : "failed"));
  };
  const confirm = () =>
    run(async () => {
      if (!(await turnOnPhonePush())) return "failed";
      setSettingUp(false);
      return "arrived";
    });

  return (
    <SettingsItem entry={PHONE_NOTICES_ENTRY} className="flex flex-col gap-3">
      <div className="flex items-start justify-between gap-6">
        <SettingsEntryLabel entry={PHONE_NOTICES_ENTRY} className="flex-1" />
        <Switch
          {...settingsControlProps(PHONE_NOTICES_ENTRY)}
          checked={relied || settingUp}
          disabled={busy}
          onCheckedChange={toggle}
          className="mt-0.5 shrink-0"
          componentId="settings.general.phone_notices"
        />
      </div>
      {(state === "failing" || state === "stopped") && (
        <p role="alert" className="text-sm text-destructive">
          {TROUBLE[state][0]}
          {appStandsIn
            ? ", so Omnigent notifies you itself while its app is running. "
            : ", and this browser can't notify you instead. "}
          {TROUBLE[state][1]}
        </p>
      )}
      {settingUp && (
        <p className="text-sm text-muted-foreground">
          In the ntfy app, sign in, open the topic and turn on Instant delivery. In Android's
          settings, set the ntfy app's battery use to Unrestricted, or notices may wait until you
          open it. Then send a test notice. Notices turn on once you say it arrived.
        </p>
      )}
      {(settingUp || relied) && (
        <div className="flex flex-wrap gap-2">
          {settingUp && topicLink !== null && (
            <Button variant="outline" asChild>
              <a {...settingsControlProps(PHONE_NOTICES_ENTRY, "topic")} href={topicLink}>
                Open the topic in ntfy
              </a>
            </Button>
          )}
          <Button
            {...settingsControlProps(PHONE_NOTICES_ENTRY, "test")}
            variant="outline"
            disabled={busy}
            onClick={() => void run(sendPhonePushTest)}
          >
            Send test notice
          </Button>
        </div>
      )}
      {test === "no session" && (
        <p role="status" className="text-sm">
          Start a session first: the test notice opens one.
        </p>
      )}
      {test === "accepted" && (
        <div role="status" className="flex flex-col gap-2 text-sm">
          <p>ntfy accepted the test notice. Did it arrive on this phone?</p>
          <div className="flex gap-2">
            <Button
              {...settingsControlProps(PHONE_NOTICES_ENTRY, "arrived")}
              disabled={busy}
              onClick={() => void confirm()}
            >
              It arrived
            </Button>
            <Button
              {...settingsControlProps(PHONE_NOTICES_ENTRY, "missing")}
              variant="outline"
              onClick={() => setTest("missing")}
            >
              It didn't arrive
            </Button>
          </div>
        </div>
      )}
      {test === "missing" && (
        <p role="status" className="text-sm">
          Check in the ntfy app that you're signed in, subscribed to the topic and have Instant
          delivery on, and that Android lets ntfy show notifications and use the battery
          unrestricted.
          {relied && appStandsIn
            ? " Until it works, turn this off so Omnigent notifies you itself."
            : ""}
        </p>
      )}
      {test === "refused" && (
        <p role="alert" className="text-sm text-destructive">
          The ntfy server didn't accept the test notice. Check its address and token in the server's
          config.
        </p>
      )}
      {test === "failed" && (
        <p role="alert" className="text-sm text-destructive">
          Couldn't complete that. Try again.
        </p>
      )}
      {state === "on" && (
        <p className="text-sm text-muted-foreground">
          The server can't tell if you mute or remove the topic in the ntfy app. Send a test notice
          if you stop hearing from it.
        </p>
      )}
    </SettingsItem>
  );
}
