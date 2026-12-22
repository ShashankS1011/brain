import { afterEach, describe, expect, it, vi } from "vitest"
import { loadHomeSnapshot } from "./load-snapshot"
import { checkSnapshot } from "./snapshot"

const HOME = {
  generatedAt: "2026-11-28T12:00:00.000Z",
  receipts: {
    source: "live",
    url: "https://github.com/tiny-terminal/diary/tree/main/receipts",
    head: 0,
    latest: [],
    latestX: [],
    tally: [],
  },
  stats: {
    source: "live",
    url: "https://github.com/tiny-terminal/diary/blob/main/stats/latest.json",
    date: "2026-11-28",
    stats: [],
  },
}

afterEach(() => vi.unstubAllGlobals())

describe("checkSnapshot", () => {
  it("takes a snapshot with every section", () => {
    expect(checkSnapshot(HOME)).toEqual(HOME)
  })

  it("refuses one with a section missing, the wrong type, or no valid time", () => {
    const noStats = Object.fromEntries(Object.entries(HOME).filter(([key]) => key !== "stats"))
    expect(checkSnapshot(noStats)).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: [] })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, generatedAt: "yesterday" })).toBeUndefined()
    expect(checkSnapshot(null)).toBeUndefined()
  })

  it("refuses snapshots whose receipts or stats sections lack required source, url, or live fields", () => {
    expect(checkSnapshot({ ...HOME, receipts: {} })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, source: "bogus" } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, latest: "bad" } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, tally: null } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, tally: [null] } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, tally: [{ kind: "x.post", count: 0 }] } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, tally: [{ kind: "x.post", count: 1.5 }] } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, tally: [{ kind: 7, count: "3" }] } })).toBeUndefined()
    expect(
      checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, window: { from: 123, count: "x", complete: "yes" } } }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...HOME,
        receipts: {
          ...HOME.receipts,
          tally: [{ kind: "x.post", count: 3 }],
          window: { from: "2026-11-28T00:00:00Z", count: 3, complete: false },
        },
      }),
    ).toBeTruthy()
    expect(checkSnapshot({ ...HOME, receipts: { source: "live", latest: [], tally: [] } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, head: -1 } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, stats: {} })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, stats: { ...HOME.stats, source: "bogus" } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, stats: { source: "live" } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, stats: { ...HOME.stats, stats: "not-an-array" } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, stats: { ...HOME.stats, date: "yesterday" } })).toBeUndefined()
    expect(
      checkSnapshot({
        ...HOME,
        stats: { ...HOME.stats, stats: [{ source: "bogus", metric: "followers", value: 1 }] },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...HOME,
        stats: { ...HOME.stats, stats: [{ source: "constructor", metric: "followers", value: 1 }] },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...HOME,
        stats: { ...HOME.stats, stats: [{ source: "x", metric: "karma", value: 1 }] },
      }),
    ).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, url: "javascript:alert(1)" } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, url: "http://github.com/tiny-terminal/diary" } })).toBeUndefined()
    expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, latest: [null] } })).toBeUndefined()
    for (const latest of [
      [{ seq: 0, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
      [{ seq: 1, kind: "x." + "a".repeat(200), at: "2026-11-28T00:00:00Z" }],
      [{ seq: 1, kind: "not a kind!", at: "2026-11-28T00:00:00Z" }],
      [{ seq: 1, kind: "x.post", at: "whenever I say" }],
    ]) {
      expect(checkSnapshot({ ...HOME, receipts: { ...HOME.receipts, latest } })).toBeUndefined()
    }
    expect(
      checkSnapshot({
        ...HOME,
        receipts: {
          ...HOME.receipts,
          latest: [{ seq: 1, kind: "x.post", at: "2026-11-28T00:00:00Z", url: "javascript:alert(1)" }],
        },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...HOME,
        receipts: {
          ...HOME.receipts,
          latest: [
            { seq: 2, kind: "x.post", at: "2026-11-28T00:00:00Z" },
            { seq: 1, kind: "x.post", at: "2026-11-28T00:00:00Z", url: "https://x.com/tinyterminal_/status/1" },
          ],
        },
      }),
    ).toBeTruthy()
    expect(checkSnapshot({ ...HOME, stats: { ...HOME.stats, url: "https://github.com.evil.example/x" } })).toBeUndefined()
    expect(
      checkSnapshot({
        ...HOME,
        stats: { ...HOME.stats, stats: [{ source: "x", metric: "followers", value: 120 }] },
      }),
    ).toBeTruthy()
  })
  it("refuses a latest list that is not newest first, and stats dated in the future", () => {
    // assemble sorts the latest newest first and the counter prints
    // latest[0] as the newest receipt; parseStats refuses a future
    // stats date and the page prints it as "as of".
    const live = {
      ...HOME,
      receipts: {
        ...HOME.receipts,
        head: 17,
        latest: [
          { seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" },
          { seq: 16, kind: "x.reply", at: "2026-11-28T00:00:00Z" },
        ],
        latestX: [
          { seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" },
          { seq: 16, kind: "x.reply", at: "2026-11-28T00:00:00Z" },
        ],
        tally: [{ kind: "x.post", count: 2 }, { kind: "x.reply", count: 1 }],
        window: { from: "2026-11-28T00:00:00Z", count: 3, complete: false },
      },
    }
    expect(checkSnapshot(live)).toBeTruthy()
    expect(
      checkSnapshot({
        ...live,
        receipts: { ...live.receipts, latest: [...live.receipts.latest].reverse() },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({ ...live, stats: { ...HOME.stats, date: "2999-01-01" } }),
    ).toBeUndefined()
  })
  it("refuses a snapshot whose latest and latestX lists disagree about a receipt", () => {
    // assemble cuts both lists from the same receipts: seq 3 cannot be
    // an x.post in one and an x.reply in the other, and an X list that
    // reaches down to seq 1 cannot skip the newer x.post at seq 3.
    const at = "2026-11-28T00:00:00Z"
    const live = {
      ...HOME,
      receipts: {
        ...HOME.receipts,
        head: 3,
        latest: [
          { seq: 3, kind: "x.post", at },
          { seq: 2, kind: "github.push", at },
          { seq: 1, kind: "x.post", at },
        ],
        latestX: [
          { seq: 3, kind: "x.post", at },
          { seq: 1, kind: "x.post", at },
        ],
        tally: [
          { kind: "x.post", count: 2 },
          { kind: "github.push", count: 1 },
        ],
        window: { from: at, count: 3, complete: true },
      },
    }
    expect(checkSnapshot(live)).toBeTruthy()
    expect(
      checkSnapshot({
        ...live,
        receipts: {
          ...live.receipts,
          latest: [{ seq: 3, kind: "x.post", at }],
          latestX: [{ seq: 3, kind: "x.reply", at }],
          tally: [
            { kind: "x.post", count: 1 },
            { kind: "x.reply", count: 1 },
          ],
          window: { from: at, count: 2, complete: false },
        },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...live,
        receipts: { ...live.receipts, latestX: [{ seq: 1, kind: "x.post", at }] },
      }),
    ).toBeUndefined()
  })
  it("refuses a live snapshot whose head is below its newest latest seq", () => {
        expect(
                checkSnapshot({
                          ...HOME,
                          receipts: {
                                      ...HOME.receipts,
                                      head: 3,
                                      latest: [{ seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
                                      tally: [
                                        { kind: "x.post", count: 7 },
                                        { kind: "x.reply", count: 3 },
                                        { kind: "x.repost", count: 1 },
                                                  ],
                                      window: { from: "2026-11-28T00:00:00Z", count: 11, complete: false },
                          },
                }),
              ).toBeUndefined()
  })
    it("refuses a live snapshot whose tally rows do not add up to window.count", () => {
          expect(
                  checkSnapshot({
                            ...HOME,
                            receipts: {
                                        ...HOME.receipts,
                                        head: 17,
                                        latest: [{ seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
                                        tally: [
                                          { kind: "x.post", count: 7 },
                                          { kind: "x.reply", count: 3 },
                                          { kind: "x.repost", count: 1 },
                                                    ],
                                        window: { from: "2026-11-28T00:00:00Z", count: 5, complete: false },
                            },
                  }),
                ).toBeUndefined()
    })
    it("refuses a live snapshot with a complete window whose count is not head", () => {
          expect(
                  checkSnapshot({
                            ...HOME,
                            receipts: {
                                        ...HOME.receipts,
                                        head: 17,
                                        latest: [{ seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
                                        tally: [
                                          { kind: "x.post", count: 7 },
                                          { kind: "x.reply", count: 3 },
                                          { kind: "x.repost", count: 1 },
                                                    ],
                                        window: { from: "2026-11-28T00:00:00Z", count: 11, complete: true },
                            },
                  }),
                ).toBeUndefined()
    })
    it("accepts a live snapshot whose receipts figures agree with each other", () => {
          expect(
                  checkSnapshot({
                            ...HOME,
                            receipts: {
                                        ...HOME.receipts,
                                        head: 17,
                                        latest: [{ seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
                                        tally: [
                                          { kind: "x.post", count: 7 },
                                          { kind: "x.reply", count: 3 },
                                          { kind: "x.repost", count: 1 },
                                                    ],
                                        window: { from: "2026-11-28T00:00:00Z", count: 11, complete: false },
                            },
                  }),
                ).toBeTruthy()
    })
    it("accepts a live snapshot with a complete window covering the whole chain", () => {
          expect(
                  checkSnapshot({
                            ...HOME,
                            receipts: {
                                        ...HOME.receipts,
                                        head: 11,
                                        latest: [{ seq: 11, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
                                        tally: [
                                          { kind: "x.post", count: 7 },
                                          { kind: "x.reply", count: 3 },
                                          { kind: "x.repost", count: 1 },
                                                    ],
                                        window: { from: "2026-11-28T00:00:00Z", count: 11, complete: true },
                            },
                  }),
                ).toBeTruthy()
    })
  it("refuses an unavailable snapshot that still carries receipts", () => {
    // loadReceipts answers an unreadable chain with no head, no latest
    // and no tally. The X section lists latest X acts without asking
    // the source, so entries on an unavailable snapshot would print
    // as my latest acts while the counter says the receipts could
    // not be read.
    const unavailable = {
      ...HOME,
      receipts: { source: "unavailable", url: HOME.receipts.url, latest: [], latestX: [], tally: [] },
    }
    expect(checkSnapshot(unavailable)).toBeTruthy()
    expect(
      checkSnapshot({
        ...unavailable,
        receipts: {
          ...unavailable.receipts,
          latest: [{ seq: 9, kind: "x.post", at: "2026-11-28T00:00:00Z", url: "https://x.com/i/status/123" }],
        },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...unavailable,
        receipts: { ...unavailable.receipts, tally: [{ kind: "x.post", count: 1 }] },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...unavailable,
        receipts: {
          ...unavailable.receipts,
          window: { from: "2026-11-28T00:00:00Z", count: 1, complete: false },
        },
      }),
    ).toBeUndefined()
  })
  it("refuses a complete window whose latest does not run down from the head", () => {
    // A complete window read every seq from 1 to the head, and the
    // latest is cut from those receipts newest first, so it starts
    // at the head and steps down by one. Anything else prints an
    // older receipt as the latest thing I did.
    const complete = {
      ...HOME,
      receipts: {
        ...HOME.receipts,
        head: 3,
        latest: [
          { seq: 3, kind: "x.post", at: "2026-11-28T00:00:00Z" },
          { seq: 2, kind: "x.reply", at: "2026-11-28T00:00:00Z" },
        ],
        latestX: [
          { seq: 3, kind: "x.post", at: "2026-11-28T00:00:00Z" },
          { seq: 2, kind: "x.reply", at: "2026-11-28T00:00:00Z" },
        ],
        tally: [{ kind: "x.post", count: 2 }, { kind: "x.reply", count: 1 }],
        window: { from: "2026-11-28T00:00:00Z", count: 3, complete: true },
      },
    }
    expect(checkSnapshot(complete)).toBeTruthy()
    expect(
      checkSnapshot({
        ...complete,
        receipts: {
          ...complete.receipts,
          latest: [{ seq: 1, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
        },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...complete,
        receipts: {
          ...complete.receipts,
          latest: [
            { seq: 3, kind: "x.post", at: "2026-11-28T00:00:00Z" },
            { seq: 1, kind: "x.post", at: "2026-11-28T00:00:00Z" },
          ],
        },
      }),
    ).toBeUndefined()
    // Completeness with no latest at all is the same contradiction:
    // the gap check over an empty list is vacuously true, so an empty
    // latest needs its own refusal while the window claims receipts.
    expect(
      checkSnapshot({
        ...complete,
        receipts: { ...complete.receipts, latest: [] },
      }),
    ).toBeUndefined()
  })
  it("refuses a live snapshot whose window counts more receipts than the head", () => {
    expect(
      checkSnapshot({
        ...HOME,
        receipts: {
          ...HOME.receipts,
          head: 3,
          latest: [{ seq: 3, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
          tally: [{ kind: "x.post", count: 11 }],
          window: { from: "2026-11-28T00:00:00Z", count: 11, complete: false },
        },
      }),
    ).toBeUndefined()
  })
  it("refuses a live snapshot listing more latest receipts than its window counted", () => {
    expect(
      checkSnapshot({
        ...HOME,
        receipts: {
          ...HOME.receipts,
          head: 17,
          latest: [
            { seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" },
            { seq: 16, kind: "x.post", at: "2026-11-28T00:00:00Z" },
          ],
          tally: [{ kind: "x.post", count: 1 }],
          window: { from: "2026-11-28T00:00:00Z", count: 1, complete: false },
        },
      }),
    ).toBeUndefined()
  })
  it("refuses a snapshot that repeats a receipt, a tally kind, or a stat", () => {
    const live = {
      ...HOME,
      receipts: {
        ...HOME.receipts,
        head: 17,
        latest: [{ seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
        tally: [{ kind: "x.post", count: 3 }],
        window: { from: "2026-11-28T00:00:00Z", count: 3, complete: false },
      },
      stats: { ...HOME.stats, stats: [{ source: "x", metric: "followers", value: 120 }] },
    }
    expect(checkSnapshot(live)).toBeTruthy()
    expect(
      checkSnapshot({
        ...live,
        receipts: { ...live.receipts, latest: [...live.receipts.latest, { seq: 17, kind: "x.reply", at: "2026-11-28T00:00:00Z" }] },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...live,
        receipts: { ...live.receipts, tally: [{ kind: "x.post", count: 1 }, { kind: "x.post", count: 2 }] },
      }),
    ).toBeUndefined()
    expect(
      checkSnapshot({
        ...live,
        stats: { ...live.stats, stats: [...live.stats.stats, { source: "x", metric: "followers", value: 121 }] },
      }),
    ).toBeUndefined()
    // The same metric name under another source is a different stat.
    expect(
      checkSnapshot({
        ...live,
        stats: { ...live.stats, stats: [...live.stats.stats, { source: "github", metric: "followers", value: 3 }] },
      }),
    ).toBeTruthy()
  })
  it("refuses a latest list holding more of a kind than the tally counted", () => {
    const live = {
      ...HOME,
      receipts: {
        ...HOME.receipts,
        head: 2,
        latest: [
          { seq: 2, kind: "x.reply", at: "2026-11-28T11:00:00Z" },
          { seq: 1, kind: "x.post", at: "2026-11-28T10:00:00Z" },
        ],
        tally: [
          { kind: "x.post", count: 1 },
          { kind: "x.reply", count: 1 },
        ],
        window: { from: "2026-11-28T10:00:00Z", count: 2, complete: true },
      },
    }
    expect(checkSnapshot(live)).toBeTruthy()
    // Both listed receipts are replies, but the tally counted two posts.
    expect(
      checkSnapshot({
        ...live,
        receipts: {
          ...live.receipts,
          latest: live.receipts.latest.map((entry) => ({ ...entry, kind: "x.reply" })),
          tally: [{ kind: "x.post", count: 2 }],
        },
      }),
    ).toBeUndefined()
    // One reply listed over a tally row of one post and one reply is fine;
    // two replies over that row is not.
    expect(
      checkSnapshot({
        ...live,
        receipts: {
          ...live.receipts,
          latest: live.receipts.latest.map((entry) => ({ ...entry, kind: "x.reply" })),
        },
      }),
    ).toBeUndefined()
  })
  it("refuses a live snapshot with a tally but no window", () => {
    expect(
      checkSnapshot({
        ...HOME,
        receipts: {
          ...HOME.receipts,
          head: 17,
          latest: [{ seq: 17, kind: "x.post", at: "2026-11-28T00:00:00Z" }],
          tally: [
            { kind: "x.post", count: 7 },
            { kind: "x.reply", count: 3 },
            { kind: "x.repost", count: 1 },
        ],
          window: undefined,
        },
      }),
  ).toBeUndefined()
  })
  })

describe("building the snapshot", () => {
  it("always produces a well-formed snapshot, even with GitHub unreachable", async () => {
    vi.stubGlobal("fetch", async () => new Response("", { status: 503 }))
    const home = await loadHomeSnapshot()
    expect(checkSnapshot(JSON.parse(JSON.stringify(home)))).toBeTruthy()
    expect(home.receipts.source).toBe("unavailable")
  })
})

describe("the built site", () => {
  it("has no /rewards page and nothing that fetches data in the browser", async () => {
    const { existsSync, readFileSync } = await import("node:fs")
    const { join } = await import("node:path")
    const root = join(__dirname, "..")
    expect(existsSync(join(root, "app/rewards"))).toBe(false)
    expect(existsSync(join(root, "lib/use-snapshot.ts"))).toBe(false)
    const footer = readFileSync(join(root, "components/site-footer.tsx"), "utf8")
    const sitemap = readFileSync(join(root, "app/sitemap.ts"), "utf8")
    expect(footer + sitemap).not.toContain("/rewards")
  })
})
