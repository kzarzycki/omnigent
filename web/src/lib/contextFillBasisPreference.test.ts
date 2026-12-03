import { afterEach, describe, expect, it } from "vitest";

import { readContextFillBasis, writeContextFillBasis } from "./contextFillBasisPreference";

afterEach(() => window.localStorage.clear());

describe("contextFillBasisPreference", () => {
  it("defaults to the autocompaction window", () => {
    expect(readContextFillBasis()).toBe("compaction");
  });

  it("persists a switch to the model window and back", () => {
    writeContextFillBasis("model");
    expect(readContextFillBasis()).toBe("model");
    writeContextFillBasis("compaction");
    expect(readContextFillBasis()).toBe("compaction");
  });

  it("ignores a malformed stored value", () => {
    window.localStorage.setItem("omnigent:context-fill-basis", "bogus");
    expect(readContextFillBasis()).toBe("compaction");
  });
});
