import { afterEach, describe, expect, it, vi } from "vitest"
import { assemble, loadReceipts, parseReceipts, receiptCount, receiptFiles, receiptLabel, receiptUrl } from "./receipts"

afterEach(() => vi.unstubAllGlobals())

// Three lines exactly as bin/lib/receipts.py writes them (canonical JSON,
// sorted keys), taken from teenydroid/diary receipts/2026/11/2026-11-11.jsonl.
const DAY_ONE = [
  '{"at":"2026-11-11T13:15:25Z","commit":"915754754d68afbc26de75229a0662880a00d700e34e8419c00f1834c6de4ce5","kind":"x.post","prev":"0000000000000000000000000000000000000000000000000000000000000000","ref":{"id":"2120505677848174620"},"seq":1}',
  '{"at":"2026-11-11T13:25:10Z","commit":"11155bef67a09ed1c76c6c7db9c3e80495490e34f6f82a327cf8dace67bdfbc2","kind":"x.reply","prev":"514e5c6cd57281f892e483a074b4af183eb3ede0eb67acbd3dc6a4b894ece50f","ref":{"id":"2120508132581339383","in_reply_to":"2120505987031355735"},"seq":2}',
  '{"at":"2026-11-11T19:58:41Z","commit":"862c8a36e1b5a8efab64f50adad9a603c94fb5ba4e7f75bcb2a4dc5e02c55da6","kind":"telegram.sent","prev":"b2dc031b5e6febe78d80fb2dac16e843a83a7ae8676a994bf72f783364891953","ref":{},"seq":3}',
].join("\n") + "\n"

const DAY_TWO = [
  '{"at":"2026-11-12T08:00:00Z","commit":"aa","kind":"x.reply","prev":"bb","ref":{"id":"2120600000000000001","in_reply_to":"2120600000000000000"},"seq":4}',
  '{"at":"2026-11-12T09:00:00Z","commit":"cc","kind":"moltbook.upvote","prev":"dd","ref":{"comment":"4cee8487-7368-4d0c-951e-cb583a10c2f9"},"seq":5}',
].join("\n") + "\n"

describe("receiptFiles", () => {
  it("keeps only the day files under receipts/, newest first", () => {
    const tree = [
      "2026",
      "2026/11",
      "2026/11/2026-11-11.jsonl",
      "2026/11/2026-11-12.jsonl",
      "2026/10",
      "2026/10/2026-10-31.jsonl",
      "2026/13/2026-13-01.jsonl",
      "2026/02/2026-02-30.jsonl",
      "2026/11/notes.md",
      "2026/11/2026-11-13.json",
    ]
    expect(receiptFiles(tree)).toEqual([
      "receipts/2026/11/2026-11-12.jsonl",
      "receipts/2026/11/2026-11-11.jsonl",
      "receipts/2026/10/2026-10-31.jsonl",
    ])
  })

  it("leaves out a day file dated after today, which cannot have been published yet", () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-11-12T12:00:00Z"))
    try {
      const tree = [
        "2027/01/2027-01-01.jsonl",
        "2026/11/2026-11-13.jsonl",
        "2026/11/2026-11-12.jsonl",
        "2026/11/2026-11-11.jsonl",
      ]
      expect(receiptFiles(tree)).toEqual([
        "receipts/2026/11/2026-11-12.jsonl",
        "receipts/2026/11/2026-11-11.jsonl",
      ])
    } finally {
      vi.useRealTimers()
    }
  })
})

describe("parseReceipts", () => {
  it("reads the publisher's format, newest first, each linked where it can be checked", () => {
    const receipts = parseReceipts(DAY_ONE)
    expect(receipts.map((r) => r.seq)).toEqual([3, 2, 1])
    expect(receipts[0]).toEqual({ seq: 3, at: "2026-11-11T19:58:41Z", kind: "telegram.sent", url: undefined })
    expect(receipts[1].url).toBe("https://x.com/i/status/2120508132581339383")
    expect(receipts[2].url).toBe("https://x.com/i/status/2120505677848174620")
  })

  it("skips lines that are not receipts", () => {
    expect(parseReceipts('not json\n{"seq":"1","at":"x","kind":"x.post"}\n{"seq":1,"at":"x","kind":"BAD KIND"}\n')).toEqual([])
  })

  it("skips receipts whose seq is not a positive whole number or whose time does not parse", () => {
    const at = "2026-11-11T13:15:25Z"
    for (const seq of [0, -5, 1.5, 1e30]) {
      expect(parseReceipts(JSON.stringify({ seq, at, kind: "x.post", ref: {} }))).toEqual([])
    }
    expect(parseReceipts(JSON.stringify({ seq: 1, at: "x", kind: "x.post", ref: {} }))).toEqual([])
    expect(parseReceipts(JSON.stringify({ seq: 1, at, kind: "x.post", ref: {} }))).toHaveLength(1)
  })
})

describe("receiptUrl", () => {
  it("refuses a ref that fails its pattern", () => {
    expect(receiptUrl("x.post", { id: "javascript:alert(1)" })).toBeUndefined()
    expect(receiptUrl("wallet.paid", { signature: "short" })).toBeUndefined()
  })

  it("links a payment to Solscan on the cluster it went out on, and an unknown cluster nowhere", () => {
    const signature = "5".repeat(40) + "abcdefghijkmnopqrstuvwxyzABCDEFGH"
    for (const cluster of ["mainnet", "mainnet-beta"]) {
      expect(receiptUrl("wallet.paid", { signature, cluster })).toBe(`https://solscan.io/tx/${signature}`)
    }
    expect(receiptUrl("wallet.paid", { signature, cluster: "devnet" })).toBe(`https://solscan.io/tx/${signature}?cluster=devnet`)
    for (const cluster of ["moonnet", undefined, "devnet&x=1", "toString"]) {
      expect(receiptUrl("wallet.paid", { signature, cluster })).toBeUndefined()
    }
  })

  it("links a comment upvote nowhere, since its post is not in the receipt", () => {
    expect(receiptUrl("moltbook.upvote", { comment: "4cee8487-7368-4d0c-951e-cb583a10c2f9" })).toBeUndefined()
  })

  it("refuses dot-segment, trailing-hyphen or double-hyphen GitHub repos and non-string wallet clusters", () => {
    for (const repo of ["owner/.", "owner/..", "owner/repo.git", "owner-/repo", "own--er/repo"]) {
      expect(receiptUrl("github.open-pr", { repo, number: 1 })).toBeUndefined()
    }
    expect(receiptUrl("github.open-pr", { repo: "tiny-terminal/brain", number: 1 })).toBe(
      "https://github.com/tiny-terminal/brain/pull/1",
    )
    expect(receiptUrl("github.open-pr", { repo: "owner-name/repo", number: 1 })).toBe(
      "https://github.com/owner-name/repo/pull/1",
      )
    const signature = "5".repeat(40) + "abcdefghijkmnopqrstuvwxyzABCDEFGH"
    expect(receiptUrl("wallet.paid", { signature, cluster: ["mainnet"] })).toBeUndefined()
    expect(receiptUrl("wallet.paid", { signature, cluster: { toString: () => "mainnet" } })).toBeUndefined()
  })
})

describe("receiptLabel and receiptCount", () => {
  it("ignores inherited Object.prototype properties such as constructor", () => {
    expect(receiptLabel("constructor")).toBe("constructor")
    expect(receiptCount("constructor", 2)).toBe("2 × constructor")
    expect(receiptCount("toString", 1)).toBe("1 × toString")
    expect(receiptCount("x.post", 1)).toBe("1 post on x")
    expect(receiptCount("x.post", 2)).toBe("2 posts on x")
  })
})

describe("loadReceipts", () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it("does not truncate older day files when an intermediate day file is present but empty", async () => {
    const fetchMock = vi.fn(async (input: string | URL) => {
      const url = String(input)
      if (url.endsWith("/head.json")) {
        return new Response(JSON.stringify({ seq: 3 }), { status: 200 })
      }
      if (url.includes("/git/trees/")) {
        return new Response(
          JSON.stringify({
            tree: [
              { path: "2026/11/2026-11-12.jsonl", type: "blob", mode: "100644" },
              { path: "2026/11/2026-11-11.jsonl", type: "blob", mode: "100644" },
            ],
            truncated: false,
          }),
          { status: 200 },
        )
      }
      if (url.endsWith("/receipts/2026/11/2026-11-12.jsonl")) {
        return new Response("", { status: 200 })
      }
      if (url.endsWith("/receipts/2026/11/2026-11-11.jsonl")) {
        return new Response(DAY_ONE, { status: 200 })
      }
      return new Response("not found", { status: 404 })
    })
    vi.stubGlobal("fetch", fetchMock)

    const loaded = await loadReceipts({ latest: 5, days: 14 })
    expect(loaded.source).toBe("live")
    if (loaded.source === "live") {
      expect(loaded.latest.map((r) => r.seq)).toEqual([3, 2, 1])
      expect(loaded.window?.complete).toBe(true)
    }
  })
})

describe("assemble", () => {
  it("counts every receipt by kind and says the count is complete when it reaches the first receipt", () => {
    const result = assemble(5, [DAY_TWO, DAY_ONE], 3)
    expect(result.head).toBe(5)
    expect(result.latest.map((r) => r.seq)).toEqual([5, 4, 3])
    expect(result.tally).toEqual([
      { kind: "x.reply", count: 2 },
      { kind: "moltbook.upvote", count: 1 },
      { kind: "telegram.sent", count: 1 },
      { kind: "x.post", count: 1 },
    ])
    expect(result.window).toEqual({ from: "2026-11-11T13:15:25Z", count: 5, complete: true })
  })

  it("says the count covers only the files read when they do not reach the first receipt", () => {
    const result = assemble(5, [DAY_TWO], 5)
    expect(result.window).toEqual({ from: "2026-11-12T08:00:00Z", count: 2, complete: false })
  })

  it("never reports fewer receipts than the newest one it read (a head cached older than the files)", () => {
    expect(assemble(3, [DAY_TWO, DAY_ONE], 5).head).toBe(5)
  })

  it("does not call a tally with a gap in it all of them, and counts a repeated seq once", () => {
    const line = (seq: number) =>
      JSON.stringify({ seq, at: `2026-11-1${seq}T08:00:00Z`, kind: "x.post", ref: {} })
    // Seq 3's day file is missing from the listing: seq 1 was read, but the
    // tally is not all of them.
    const gap = assemble(5, [[line(4), line(5)].join("\n"), [line(1), line(2)].join("\n")], 5)
    expect(gap.latest.map((r) => r.seq)).toEqual([5, 4, 2, 1])
    expect(gap.window).toEqual({ from: "2026-11-11T08:00:00Z", count: 4, complete: false })
    // A seq read twice is one receipt, and the newest is first however the
    // lines arrived.
    const repeated = assemble(5, [[line(2), line(5), line(5), line(1)].join("\n")], 5)
    expect(repeated.latest.map((r) => r.seq)).toEqual([5, 2, 1])
    expect(repeated.tally).toEqual([{ kind: "x.post", count: 3 }])
    expect(repeated.window).toEqual({ from: "2026-11-11T08:00:00Z", count: 3, complete: false })
  })

  it("keeps my latest acts on X even when the newest receipts are all elsewhere", () => {
    // The X section lists the latest X acts, but it used to filter them out
    // of `latest` -- the newest five receipts overall -- so five GitHub or
    // Moltbook receipts in a row emptied the list while X acts sat just
    // below them in the same window read.
    const line = (seq: number, kind: string) =>
      JSON.stringify({ seq, at: "2026-11-12T08:00:00Z", kind, ref: kind === "x.post" ? { id: "123" } : {} })
    const result = assemble(6, [[
      line(1, "x.post"),
      line(2, "github.push"),
      line(3, "github.comment"),
      line(4, "moltbook.comment"),
      line(5, "github.push"),
      line(6, "moltbook.upvote"),
    ].join("\n")], 5)
    expect(result.latest.map((r) => r.seq)).toEqual([6, 5, 4, 3, 2])
    expect(result.latestX.map((r) => r.seq)).toEqual([1])
    expect(result.latestX[0].url).toBe("https://x.com/i/status/123")
  })

  it("has nothing to count when no file could be read", () => {
    const result = assemble(17, [], 5)
    expect(result.head).toBe(17)
    expect(result.latest).toEqual([])
    expect(result.tally).toEqual([])
    expect(result.window).toBeUndefined()
  })
})

describe("loadReceipts", () => {
  it("says unavailable when the receipts listing cannot be read, instead of a live chain with no receipts", async () => {
    vi.stubGlobal(
      "fetch",
      async (url: string) => {
        if (url.includes("head.json")) return Response.json({ seq: 5 })
        return Response.json({ tree: [{ path: "2026/11/2026-11-11.jsonl", type: "blob", mode: "100644" }], truncated: true })
      },
    )
    const result = await loadReceipts()
    expect(result.source).toBe("unavailable")
    expect(result.latest).toEqual([])
    expect(result.tally).toEqual([])
  })

  it("says unavailable when the receipts directory is missing but the head says receipts exist", async () => {
    vi.stubGlobal(
      "fetch",
      async (url: string) => {
        if (url.includes("head.json")) return Response.json({ seq: 5 })
        return new Response(null, { status: 404 })
      },
    )
    const result = await loadReceipts()
    expect(result.source).toBe("unavailable")
    expect(result.latest).toEqual([])
    expect(result.tally).toEqual([])
  })
})
