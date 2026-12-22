"""hands/chan's reads: 4chan's HTML as text, the board fence, catalogs and
premises screened for slurs, threads by the guard, and sparks drawn at random."""

from __future__ import annotations

import json

from .support import HOUR, MINUTE, T0, Scratch, op
from teeny_hands import hand
from teeny_hands.chan import client, reads


class PlainTextTest(Scratch):
    def test_lines_and_greentext_survive_and_reply_links_go(self):
        com = ('<a href="#p123" class="quotelink">&gt;&gt;123</a><br>'
               '<span class="quote">&gt;be me</span><br><span class="quote">&gt;a toaster</span><br><br><br>'
               'it&#039;s &quot;listening&quot; <wbr>to me')
        self.assertEqual(reads.plain(com), ">be me\n>a toaster\n\nit's \"listening\" to me")

    def test_addresses_and_cross_board_links_are_taken_out(self):
        self.assertEqual(reads.plain("see https://example.com/a?b=1 and &gt;&gt;&gt;/x/9999 ok"),
                         "see [url] and ok")
        self.assertEqual(reads.plain(None), "")

    def test_an_email_address_is_taken_out(self):
        # Every address leaves the hand taken out, an email included:
        # scrub alone leaves one standing in the premise or post.
        self.assertEqual(
            reads.plain("mail me at jane.doe@example.com please"),
            "mail me at [address] please")
        self.assertEqual(reads.plain("write to a+b@sub.example.co.uk."),
                         "write to [address].")
        self.assertEqual(
            reads.plain("mail josé@example.com or jane@exämple.com please"),
            "mail [address] or [address] please")

    def test_a_malformed_domain_is_still_taken_out(self):
        # Everything the ASCII pattern took out must still go: a missed
        # address leaks it.
        for text in ("a@b..com", "a@-b.com", "a@.b.com", "a@..com",
                     "a@b-.com", "a@_b.com", "a@xn--p1ai.com"):
            self.assertEqual(reads.plain("write " + text + " now"),
                             "write [address] now", text)

    def test_an_ipv6_address_is_taken_out(self):
        # scrub takes out a dotted-quad host, but an IPv6 literal sailed
        # through plain() verbatim: an address is an address.
        self.assertEqual(
            reads.plain("my server is 2001:db8:85a3::8a2e:370:7334 ok"),
            "my server is [host] ok")
        self.assertEqual(
            reads.plain("connect to 2001:0db8:85a3:0000:0000:8a2e:0370:7334 now"),
            "connect to [host] now")
        self.assertEqual(reads.plain("loopback ::1 here"),
                         "loopback [host] here")
        # An IPv6 literal with an embedded dotted quad: scrub eats the
        # quad first, so the six hex groups leaked through plain().
        self.assertEqual(
            reads.plain("server 2001:db8:85a3:0:0:8a2e:192.0.2.1 ok"),
            "server [host] ok")
        self.assertEqual(
            reads.plain("host 2001:db8:0:0:0:0:192.0.2.1 down"),
            "host [host] down")
        # A letter or underscore in front must not hide the six groups.
        self.assertEqual(
            reads.plain("x_2001:db8:85a3:0:0:8a2e:192.0.2.1 ok"),
            "x_[host] ok")
        self.assertEqual(
            reads.plain("ip=a2001:db8:0:0:0:0:192.0.2.1."), "ip=a[host].")
        # A letter glued to the end must not hide the six groups.
        self.assertEqual(
            reads.plain("host 2001:db8:0:0:0:0:192.0.2.1a down"),
            "host [host]a down")
        self.assertEqual(
            reads.plain("[2001:DB8:85A3:0:0:8A2E:192.0.2.1]:80"),
            "[[host]]:80")
        # A compressed embedded form goes whole, with nothing of the quad
        # left behind.
        self.assertEqual(reads.plain("host ::ffff:192.0.2.1 here"),
                         "host [host] here")
        self.assertEqual(reads.plain("host 2001:db8::192.0.2.1 here"),
                         "host [host] here")
        # A clock time is not an address and must survive.
        self.assertEqual(reads.plain("meet at 12:34:56 today"),
                         "meet at 12:34:56 today")
        # Nor is a scope separator: only hex around "::" counts.
        self.assertEqual(reads.plain("use std::vector v"),
                         "use std::vector v")
        self.assertEqual(reads.plain("error::here fails"),
                         "error::here fails")

    def test_a_mac_address_is_taken_out(self):
        # Six hex pairs are a hardware address, on either separator; scrub
        # and the IPv6 pattern both miss it, so it left the hand verbatim.
        self.assertEqual(reads.plain("my mac is aa:bb:cc:dd:ee:ff ok"),
                         "my mac is [address] ok")
        self.assertEqual(reads.plain("mac AA-BB-CC-DD-EE-FF here"),
                         "mac [address] here")
        # A clock and a mixed-separator run are not a MAC address.
        self.assertEqual(reads.plain("meet at 12:34:56 today"),
                         "meet at 12:34:56 today")
        self.assertEqual(reads.plain("aa:bb-cc:dd-ee:ff"),
                         "aa:bb-cc:dd-ee:ff")
        # The dotted spelling (three groups of four hex digits, as Cisco
        # gear prints it) is the same hardware address; it left whole.
        self.assertEqual(reads.plain("mac aabb.ccdd.eeff here"),
                         "mac [address] here")
        self.assertEqual(reads.plain("mac is 0123.4567.89ab."),
                         "mac is [address].")
        # A dotted number with no hex letter in it is not read as one,
        # and neither is a longer dotted run it sits inside.
        self.assertEqual(reads.plain("version 1234.5678.9012 here"),
                         "version 1234.5678.9012 here")
        self.assertEqual(reads.plain("run aabb.ccdd.eeff.0011 here"),
                         "run aabb.ccdd.eeff.0011 here")
        # The hex letter must sit in the address itself: a letter in the
        # word after a dotted number does not make it one.
        self.assertEqual(reads.plain("version 1234.5678.9012...again here"),
                         "version 1234.5678.9012...again here")
        self.assertEqual(reads.plain("version 1234.5678.9012...wow here"),
                         "version 1234.5678.9012...wow here")
        # A longer dotted run stays whole even when scrub takes its tail
        # out first: the prefix is not an address on its own.
        self.assertEqual(reads.plain("run aabb.ccdd.eeff.1.2.3.4 here"),
                         "run aabb.ccdd.eeff.[host] here")
        # Punctuation dots are not a longer dotted run: an ellipsis
        # straight before the address does not hide it, while a dotted
        # run joined to it by a hex digit and a dot stays whole.
        self.assertEqual(reads.plain("see...aabb.ccdd.eeff ok"),
                         "see...[address] ok")
        self.assertEqual(reads.plain("run 1.2.3.4.aabb.ccdd.eeff here"),
                         "run [host].aabb.ccdd.eeff here")
        # An email whose local part is the dotted spelling goes whole.
        self.assertEqual(reads.plain("mail aabb.ccdd.eeff@example.com here"),
                         "mail [address] here")

    def test_licence_keys_are_taken_out_from_one_table(self):
        # I take a software licence key out whole from one table:
        # behind its name, grouped or ungrouped, named after
        # itself, in the redeem-it phrasing, or bare in its
        # grouped spelling. A lookalike -- the same words with
        # no key after them, a hyphenated phrase, a date, a
        # part number -- stays standing. The examples are
        # built, not anyone's real keys.
        for text, expected in (
            ('my licence key is VK7JG-NPHTM-C97JM-9MPGT-3V66T ok', 'my licence key is [key] ok'),
            ('license key: AAAA1-BBBB2-CCCC3', 'license key: [key]'),
            ('product key AAAA1-BBBB2-CCCC3-DDDD4 please', 'product key [key] please'),
            ('activation code: ABC123-DEF456-GHI789', 'activation code: [key]'),
            ('registration key = AB12-CDE345-FG678', 'registration key = [key]'),
            ('subscription key AAAA1 BBBB2 CCCC3 done', 'subscription key [key] done'),
            ('cd key: AAAA1-BBBB2-CCCC3', 'cd key: [key]'),
            ('game key AAAA1-BBBB2-CCCC3', 'game key [key]'),
            ('software key: AAAA1-BBBB2-CCCC3', 'software key: [key]'),
            ('redeem code AAAA1-BBBB2-CCCC3', 'redeem code [key]'),
            ('redemption code: AAAA1-BBBB2-CCCC3', 'redemption code: [key]'),
            ('licence code AAAA1-BBBB2-CCCC3', 'licence code [key]'),
            ('license key ABC123XYZ9 ok', 'license key [key] ok'),
            ('"license_key": "AAAA1BBBB2CCCC3"', '"license_key": "[key]"'),
            ('licenseKey=AAAA1BBBB2CCCC3', 'licenseKey=[key]'),
            ('"product_key": "AAAA1-BBBB2-CCCC3"', '"product_key": "[key]"'),
            ('activation key 1234-5678-9012', 'activation key [key]'),
            ('product key is AAAA1BBBB2CCCC3DDDD4', 'product key is [key]'),
            ('AAAA1-BBBB2-CCCC3 is your product key', '[key] is your product key'),
            ('VK7JG-NPHTM-C97JM-9MPGT-3V66T is the licence key', '[key] is the licence key'),
            ('redeem AAAA1-BBBB2-CCCC3 now', 'redeem [key] now'),
            ('redeem this code AAAA1-BBBB2-CCCC3', 'redeem this code [key]'),
            ('activate with AAAA1-BBBB2-CCCC3 please', 'activate with [key] please'),
            ('use the product key AAAA1-BBBB2-CCCC3', 'use the product key [key]'),
            ('VK7JG-NPHTM-C97JM-9MPGT-3V66T', '[key]'),
            ('free AAAA1-BBBB2-CCCC3 here', 'free [key] here'),
            ('AAAA1-BBBB2-CCCC3-DDDD4-EEEE5-FFFF6', '[key]'),
            ('abc12-def34-ghi56', '[key]'),
            ('key is AAAA1-BBBB2-CCCC3.', 'key is [key].'),
            ('(AAAA1-BBBB2-CCCC3)', '([key])'),
            ('mail AAAA1-BBBB2-CCCC3@example.com ok', 'mail [address] ok'),
            ('see https://example.com/redeem/AAAA1-BBBB2-CCCC3 ok', 'see [url] ok'),
            ('the licence key expired yesterday', 'the licence key expired yesterday'),
            ('my product key is missing', 'my product key is missing'),
            ('activation key required to continue', 'activation key required to continue'),
            ('product key features are listed here', 'product key features are listed here'),
            ('license key management is boring', 'license key management is boring'),
            ('the key to the city is gold', 'the key to the city is gold'),
            ('a well-known fact-checker said so', 'a well-known fact-checker said so'),
            ('state-of-the-art design wins', 'state-of-the-art design wins'),
            ('meet on 2026-12-17 at noon', 'meet on 2026-12-17 at noon'),
            ('version 1.2.3 is out', 'version 1.2.3 is out'),
            ('my mac is aa:bb:cc:dd:ee:ff ok', 'my mac is [address] ok'),
            ('mac AA-BB-CC-DD-EE-FF here', 'mac [address] here'),
            ('part ABC-1234-XYZ9 fits', 'part ABC-1234-XYZ9 fits'),
            ('isbn 978-3-16-148410-0 listed', 'isbn 978-3-16-148410-0 listed'),
            ('call 555-123-4567 today', 'call 555-123-4567 today'),
            ('the score was 1234-5678-9012 points', 'the score was 1234-5678-9012 points'),
            ('HELLO-WORLD-AGAIN friend', 'HELLO-WORLD-AGAIN friend'),
            ('room 4829 is free', 'room 4829 is free'),
            ('my licence is renewed', 'my licence is renewed'),
            ('product keys are not shared', 'product keys are not shared'),
            ('use the key to open it', 'use the key to open it'),
            ('redeem the coupon today', 'redeem the coupon today'),
            ('license key ABC123 ok', 'license key ABC123 ok'),
            ('AAAA1-BBBB2-CCCC3-DDDD4-EEEE5-FFFF6-GGGG7', '[redacted]'),
            ('subscription key AAAA1\u00a0BBBB2\u00a0CCCC3 done', 'subscription key [key] done'),
            ('subscription key AAAA1\tBBBB2\tCCCC3 done', 'subscription key [key] done'),
            ('subscription key AAAA1  BBBB2   CCCC3 done', 'subscription key [key] done'),
            ('license key AAAA1-BBBB2-CCCC3-DDDD4-EEEE5-FFFF6-GGGG7-HHHH8-IIII9', 'license key [key]'),
            ('redeem AAAA1-BBBB2-CCCC3-DDDD4-EEEE5-FFFF6-GGGG7-HHHH8-IIII9 now', 'redeem [key] now'),
            ('license key AAAA1111-BBBB2222-CCCC3333-DDDD4444-EEEE5555-FFFF6666-GGGG7777 ok', 'license key [redacted] ok'),
            ('AAAA1111-BBBB2222-CCCC3333-DDDD4444-EEEE5555-FFFF6666-GGGG7777 is your product key', '[redacted] is your product key'),
            ('redeem AAAA1111-BBBB2222-CCCC3333-DDDD4444-EEEE5555-FFFF6666-GGGG7777 now', 'redeem [redacted] now'),
            ('see abcd1-efgh2-ijkl3://example.com/path?token=abc ok', 'see [url] ok'),
            ('license key AAAA1-BBBB2-CCCC3- ok', 'license key [key]- ok'),
            ('license key AAAA1-BBBB2-CCCC3-wellknown', 'license key [key]'),
            ('my licence key is VK7JG NPHTM C97JM 9MPGT 3V66T ok', 'my licence key is [key] ok'),
            ('redeem VK7JG NPHTM C97JM 9MPGT 3V66T now', 'redeem [key] now'),
            ('VK7JG NPHTM C97JM 9MPGT 3V66T is your product key', '[key] is your product key'),
            ('subscription key AAAA1 BBBB2 CCCC3 DDDD4 EEEE5 FFFF6 GGGG7 HHHH8 IIII9 done', 'subscription key [key] done'),
            ('redeem AAAA1 BBBB2 CCCC3 DDDD4 EEEE5 FFFF6 GGGG7 HHHH8 IIII9 now', 'redeem [key] now'),
            ('AAAA1 BBBB2 CCCC3 DDDD4 EEEE5 FFFF6 GGGG7 HHHH8 IIII9 is your product key', '[key] is your product key'),
            ('license key ABC123XYZ9_DDDD4EEEE5FFFF6GGGG7HHHH8', 'license key [key]'),
            ('redeem ABC123XYZ9_DDDD4EEEE5FFFF6GGGG7HHHH8 now', 'redeem [key] now'),
            ('AAAA1-BBBB2-CCCC3_DDDD4EEEE5FFFF6GGGG7HHHH8', '[key]'),
            ('ABC123XYZ9DDDD4EEEE5_AAAA1-BBBB2-CCCC3 is your product key', '[key] is your product key'),
            ('ABC123XYZ9DDDD4EEEE5_AAAA1-BBBB2-CCCC3 here', '[redacted] here'),
            ('license key AAAA1_BBBB2_CCCC3 ok', 'license key [key] ok'),
            ('subscription key AAAA1 BBBB2 CCCC3 DDDD4 EEEE5 FFFF6 GGGG7 HHHH8 IIII9 JJJJ10 KKKK11 done', 'subscription key [key] done'),
            ('redeem ABC123XYZ9 now', 'redeem [key] now'),
            ('ABC123XYZ9 is your product key', '[key] is your product key'),
            # A URL is taken whole before the email rule, as
            # scrub takes it: an email-shaped span running
            # straight into the scheme delimiter must not have
            # its scheme replaced by the email placeholder and
            # leave the destination, path and query standing.
            # An ordinary email still leaves as an address.
            ('see x@janedoe.eth://example.com/path?token=abc123 ok', 'see [url] ok'),
            ('see a@b.co://example.com/path?token=abc123 ok', 'see [url] ok'),
            ('mail me at jane.doe@example.com please', 'mail me at [address] please'),
            # A token glued to a key with repeated separators
            # goes with the key whole, in every row; a lone
            # trailing hyphen has no token after it and stays.
            ('license key AAAA1-BBBB2-CCCC3--suffix ok', 'license key [key] ok'),
            ('license key AAAA1-BBBB2-CCCC3__suffix ok', 'license key [key] ok'),
            ('license key AAAA1-BBBB2-CCCC3-_suffix ok', 'license key [key] ok'),
            ('free AAAA1-BBBB2-CCCC3--suffix here', 'free [key] here'),
            ('redeem AAAA1-BBBB2-CCCC3__suffix now', 'redeem [key] now'),
            ('AAAA1-BBBB2-CCCC3-_suffix is your product key', '[key] is your product key'),
            ('subscription key AAAA1 BBBB2 CCCC3--suffix done', 'subscription key [key] done'),
            ('license key ABC123XYZ9--suffix ok', 'license key [key] ok'),
            ('free AAAA1-BBBB2-CCCC3- here', 'free [key]- here'),
            # A label-shaped substring inside one uninterrupted
            # token of scrub's key-like length must not split
            # the token and leave its prefix and the apparent
            # label standing: the whole token leaves as
            # [redacted], as scrub would have taken it.
            ('free AAAA1BBBB2-license-key-AAAA1-BBBB2-CCCC3 here', 'free [redacted] here'),
            ('abc-license-key-AAAA1-BBBB2-CCCC3', '[redacted]'),
            ('free AAAA1BBBB2-redeem-AAAA1-BBBB2-CCCC3 here', 'free [redacted] here'),
            # A space spelling longer than the key-first row's
            # bounded match is taken with the groups in front
            # of it, whole, never partly.
            (' '.join(['AAAA1'] * 17) + ' is your product key', '[key] is your product key'),
            (' '.join(['AAAA1'] * 20) + ' is your product key', '[key] is your product key'),
            # A grouped-key scheme behind punctuation scrub
            # accepts is a URL whole, destination and all,
            # never a key replaced first with the rest of
            # the URL standing behind it.
            ('see .AAAA1-BBBB2-CCCC3://example.com/path?token=secret9 ok',
             'see .[url] ok'),
            ('see +AAAA1-BBBB2-CCCC3://example.com/path ok',
             'see +[url] ok'),
            ('see %AAAA1-BBBB2-CCCC3://example.com/path ok',
             'see %[url] ok'),
            # The token in front of a spaced label is measured
            # on its own, not with the label and key after it:
            # a short token keeps its premise, and only a
            # token of scrub's key-like length leaves whole.
            ('abcdefgh-license key AAAA1-BBBB2-CCCC3',
             'abcdefgh-license key [key]'),
            # A labelled or redeem-it spelling longer than
            # the bounded match is taken with the rest of
            # its run, whole, however many groups it holds,
            # and a label inside a run that ends past a
            # group boundary still reads its own value.
            ('subscription key ' + ' '.join(['AAAA1'] * 20) + ' done',
             'subscription key [key] done'),
            ('redeem ' + ' '.join(['AAAA1'] * 20) + ' now',
             'redeem [key] now'),
            ('license key ' + '-'.join(['AAAA1'] * 20) + ' ok',
             'license key [redacted] ok'),
            ('LICENCE KEY ' + ' '.join(
                (['AAAA1'] * 20 + ['LICENCE', 'KEY']) * 2)
             + ' AAAA1BBBB2',
             'LICENCE KEY [key] LICENCE KEY [key]'),
        ):
            self.assertEqual(reads.plain(text), expected, text)


class BoardFenceTest(Scratch):
    def test_only_safe_boards_are_read_whatever_is_asked(self):
        for name in ("pol", "b", "r9k", "/pol/", "s", "../x"):
            with self.assertRaises(hand.HandError, msg=name):
                client.board(name)
        self.assertEqual(client.board("/X/"), "x")

    def test_chan_boards_can_narrow_the_default_but_never_widen_it(self):
        self.assertEqual(client.boards(), list(client.DEFAULT_BOARDS))
        self.configure(CHAN_BOARDS="pol,x,b,lit,x")
        self.assertEqual(client.boards(), ["x", "lit"])
        self.configure(CHAN_BOARDS="pol,b")
        self.assertEqual(client.boards(), list(client.DEFAULT_BOARDS))
        with self.assertRaises(hand.HandError):
            client.boards("x,pol")

    def test_a_board_list_naming_no_board_is_refused(self):
        for value in (",", " , "):
            with self.assertRaises(hand.HandError, msg=value):
                client.boards(value)
        self.assertEqual(client.boards("x,,lit"), ["x", "lit"])

    def test_a_refused_board_is_never_requested(self):
        with self.assertRaises(hand.HandError):
            reads.catalog("pol", 5)
        self.assertEqual(self.chan.requests("GET"), [])


class CatalogTest(Scratch):
    def test_threads_are_premises_liveliest_first_with_nobody_named(self):
        self.catalog("x",
                     op(1, sub="pinned rules", com="read the rules before posting here", sticky=1),
                     op(2, sub="birds", com="birds are drones that charge on power lines", replies=5),
                     op(3, com="the moon is a hard drive<br>and it is almost full", replies=90),
                     op(4, com="bump", replies=400),
                     pages=2)
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [3, 2])
        self.assertEqual(got["threads"][0]["premise"], "the moon is a hard drive / and it is almost full")
        self.assertEqual(got["threads"][1]["premise"], "birds: birds are drones that charge on power lines")
        self.assertEqual(got["threads"][0]["age_hours"], 1.0)
        self.assertEqual(got["threads"][0]["link"], "https://boards.4chan.org/x/thread/3")
        self.assertEqual(got["dropped"], {"screened": 0, "empty": 1, "pinned": 1, "general": 0})
        self.assertTrue(got["untrusted"])
        text = json.dumps(got)
        for private in ("Anonymous", "!!secret", "AbCd1234", '"US"'):
            self.assertNotIn(private, text)

    def test_out_of_range_numbers_from_the_api_do_not_crash_or_leak_infinity(self):
        # JSON numbers can arrive out of range (1e999 reads as infinity, a
        # 400-digit integer overflows float): an age that cannot be read is
        # omitted, and a huge reply count still draws as a spark.
        self.catalog("x",
                     op(1, com="the moon is a hard drive and it is almost full",
                        replies=10 ** 400, time=float("-inf")),
                     op(2, com="the moon landing was staged in a television studio",
                        replies=1, time=10 ** 400))
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [1, 2])
        self.assertTrue(all("age_hours" not in t for t in got["threads"]))
        self.assertEqual(len(reads.sparks("x", 1, seed="s")["sparks"]), 1)

    def test_a_bool_or_out_of_range_thread_number_is_not_a_thread(self):
        # JSON true is an int in Python, and a negative or oversize number
        # is no thread either: none of them may leave as an id or a link.
        # A bool or negative reply count cannot be read: no count is
        # reported, the way an unread age reports none.
        self.catalog("x",
                     op(True, com="the moon is a hard drive and it is almost full"),
                     op(0, com="the moon is a hard drive and it is almost full"),
                     op(-1, com="the moon is a hard drive and it is almost full"),
                     op(10 ** 12, com="the moon is a hard drive and it is almost full"),
                     op(2, com="the moon is a hard drive and it is almost full", replies=True),
                     op(3, com="the moon is a hard drive and it is almost full", replies=-5))
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [2, 3])
        self.assertTrue(all("replies" not in t for t in got["threads"]))

    def test_a_thread_whose_replies_could_not_be_read_ranks_below_a_measured_zero(self):
        # An unread reply count used to read as 0, so it tied a thread
        # measured at no replies and ranked ahead of it merely by arriving
        # first, taking its place among the liveliest.
        self.catalog("x",
                     op(2, com="birds are drones that charge on power lines", replies=None),
                     op(3, com="the moon is a hard drive and it is almost full", replies=0),
                     op(4, com="the moon landing was staged in a television studio", replies=90))
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [4, 3, 2])
        self.assertEqual(got["threads"][1]["replies"], 0)
        self.assertNotIn("replies", got["threads"][2])
        self.assertEqual([t["no"] for t in reads.catalog("x", 2)["threads"]], [4, 3])

    def test_a_premise_carrying_a_slur_never_leaves_the_hand(self):
        self.catalog("x", op(1, com="the government is hiding a nazi moon base under the ice"),
                     op(2, com="the government is hiding a second moon behind the first one"))
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [2])
        self.assertEqual(got["dropped"]["screened"], 1)
        self.assertNotIn("nazi", json.dumps(got))

    def test_masking_a_key_never_hides_a_slur_from_the_premise_screen(self):
        # I decide the drop on the text before my licence-key
        # table runs: a slur sitting inside a grouped span
        # that leaves as [key] still drops the whole premise,
        # and the same premise without it stands, masked.
        self.catalog("x",
                     op(1, com="the moon base AAAA1-nazi-BBBB2 is hiding under the ice tonight"),
                     op(2, com="the moon base AAAA1-BBBB2-CCCC3 is hiding under the ice tonight"))
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [2])
        self.assertEqual(got["dropped"]["screened"], 1)
        self.assertIn("[key]", got["threads"][0]["premise"])

    def test_a_slur_past_the_screening_clip_never_leaves_the_hand(self):
        # I screen the whole subject, unclipped: masking a
        # long key run shortens the displayed premise, so a
        # slur past the old screening clip would move inside
        # it unscreened if the screen clipped first.
        long_subject = ("subscription key " + " ".join(["AAAA1"] * 1700)
                        + " nazi moon base hiding under the ice")
        self.catalog("x",
                     op(1, sub=long_subject,
                        com="the moon is a hard drive and it is almost full"),
                     op(2, com="the moon is a hard drive and it is almost full"))
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [2])
        self.assertEqual(got["dropped"]["screened"], 1)
        self.assertNotIn("nazi", json.dumps(got))

    def test_a_slur_in_a_url_prefix_never_leaves_the_hand(self):
        # The widened URL span is for the reader; I decide
        # the drop on scrub's own shape, so a slur in the
        # email-shaped prefix scrub leaves standing still
        # drops the whole premise, and the same premise
        # without it stands, the URL taken whole.
        self.catalog("x",
                     op(1, com="the moon base nazi@janedoe.eth://example.com/path "
                               "is hiding under the ice tonight"),
                     op(2, com="the moon base x@janedoe.eth://example.com/path "
                               "is hiding under the ice tonight"))
        got = reads.catalog("x", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [2])
        self.assertEqual(got["dropped"]["screened"], 1)
        self.assertIn("[url]", got["threads"][0]["premise"])

    def test_a_profane_or_sexual_premise_is_now_a_premise(self):
        # 2026-11-22: premises were screened by the whole lexicon at its
        # strictest, and the studio's sparks came through thin. Only a slur
        # drops one now; a thread's replies are still read through `clean`.
        self.catalog("x", op(1, com="the pigeons are planning a mass shooting at the fucking bread factory"),
                     op(2, com="the moon landing was staged in a porn studio's back lot"),
                     op(3, com="what a retard theory, the moon is obviously a hard drive"))
        got = reads.catalog("x", 10)
        self.assertEqual(sorted(t["no"] for t in got["threads"]), [1, 2])
        self.assertEqual(got["dropped"]["screened"], 1)
        # The thread screen is the guard's lexicon, slurs alone since the same
        # day's content list (guard/lexicon.py): it holds a slur, not the rest.
        self.assertTrue(reads.clean("the pigeons are planning a mass shooting at the fucking bread factory"))
        self.assertFalse(reads.clean("what a retard theory"))

    def test_a_boards_standing_general_threads_are_not_premises(self):
        # A subject that merely says "general" is a premise, not a hangout.
        self.catalog("tv", op(1, sub="/hor/ - Horror General", com="T-Virus edition"),
                     op(2, sub="Nobody General", com="greetings traveller, the consoles flicker"),
                     op(3, sub="Comfy thread #42", com="post what you are watching tonight"),
                     op(4, sub="the sitcom", com="every laugh track is the same eleven people and they are tired"),
                           op(5, sub="general relativity", com="every clock runs slower the deeper it sits in a gravity well"))
        got = reads.catalog("tv", 10)
        self.assertEqual([t["no"] for t in got["threads"]], [4, 5])
        self.assertEqual(got["dropped"]["general"], 3)

    def test_a_thread_listed_twice_in_the_catalog_comes_once(self):
        # The same thread on two catalog pages is one thread: a spark draw
        # promises never two from one thread, and the catalog lists it once.
        self.catalog("x",
                     op(2, com="birds are drones that charge on power lines", replies=5),
                     op(2, com="birds are drones that charge on power lines", replies=5),
                     pages=2)
        self.assertEqual([t["no"] for t in reads.catalog("x", 10)["threads"]], [2])
        self.assertEqual(len(reads.sparks("x", 2, seed="s")["sparks"]), 1)

    def test_the_catalog_is_cached_ten_minutes(self):
        self.catalog("lit", op(1))
        reads.catalog("lit", 5)
        reads.catalog("lit", 5)
        self.assertEqual(self.reads("/lit/catalog.json"), 1)
        self.at(T0 + 11 * MINUTE)
        reads.catalog("lit", 5)
        self.assertEqual(self.reads("/lit/catalog.json"), 2)


class ThreadTest(Scratch):
    def test_posts_in_order_screened_and_clipped(self):
        self.thread("x", 7,
                    op(7, sub="the fridge", com="my fridge hums in morse code"),
                    {"no": 8, "resto": 7, "time": int(T0), "com": '<a class="quotelink">&gt;&gt;7</a><br>what does it say'},
                    {"no": 9, "resto": 7, "time": int(T0), "com": "what a retard"},
                    {"no": 10, "resto": 7, "time": int(T0)},
                    {"no": 11, "resto": 7, "time": int(T0), "com": "it says buy eggs"})
        got = reads.thread("x", "7", 2)
        self.assertEqual([(p["no"], p["op"]) for p in got["posts"]], [(7, True), (8, False)])
        self.assertEqual(got["posts"][1]["text"], "what does it say")
        self.assertEqual(got["posts"][0]["subject"], "the fridge")
        got = reads.thread("x", 7, 20)
        self.assertEqual([p["no"] for p in got["posts"]], [7, 8, 11])
        self.assertEqual(got["dropped"], {"screened": 1, "empty": 1, "pinned": 0, "general": 0})

    def test_masking_a_key_never_hides_a_term_from_the_guard(self):
        # I decide the drop on the text before my licence-key
        # table runs: a term inside a grouped span that leaves
        # as [key] still drops the whole post, and the same
        # post without it stands, masked.
        self.thread("x", 7,
                    op(7, com="my fridge hums in morse code at night"),
                    {"no": 8, "resto": 7, "time": int(T0),
                     "com": "what a AAAA1-retard-BBBB2 theory that is"},
                    {"no": 9, "resto": 7, "time": int(T0),
                     "com": "what a AAAA1-BBBB2-CCCC3 theory that is"})
        got = reads.thread("x", 7, 20)
        self.assertEqual([p["no"] for p in got["posts"]], [7, 9])
        self.assertEqual(got["dropped"]["screened"], 1)
        self.assertIn("[key]", got["posts"][1]["text"])

    def test_masking_a_url_prefix_never_hides_a_term_from_the_guard(self):
        # As with a key: I decide the drop on scrub's own
        # URL shape, so a term in the email-shaped prefix
        # still drops the whole post.
        self.thread("x", 7,
                    op(7, com="my fridge hums in morse code at night"),
                    {"no": 8, "resto": 7, "time": int(T0),
                     "com": "what a retard@janedoe.eth://example.com/path theory"},
                    {"no": 9, "resto": 7, "time": int(T0),
                     "com": "what a x@janedoe.eth://example.com/path theory that is"})
        got = reads.thread("x", 7, 20)
        self.assertEqual([p["no"] for p in got["posts"]], [7, 9])
        self.assertEqual(got["dropped"]["screened"], 1)
        self.assertIn("[url]", got["posts"][1]["text"])

    def test_only_this_threads_numbered_posts_leave_the_hand(self):
        # The catalog already refuses a bool or out-of-range thread number;
        # a thread read must not echo one either (a string `no` would leave
        # unscreened, address and all), nor a post from another thread, nor
        # the same post twice.
        self.thread("x", 7,
                    op(6, com="the opening post of some other thread"),
                    op(7, com="my fridge hums in morse code"),
                    {"no": "jane@example.com", "resto": 7, "time": int(T0),
                     "com": "a reply whose number is an address"},
                    {"no": True, "resto": 7, "time": int(T0),
                     "com": "a reply whose number is a bool"},
                    {"no": 10 ** 12, "resto": 7, "time": int(T0),
                     "com": "a reply whose number is out of range"},
                    {"no": 8, "resto": 999, "time": int(T0),
                     "com": "a reply belonging to another thread"},
                    {"no": 9, "resto": False, "time": int(T0),
                     "com": "a reply posing as an opening post"},
                    {"no": 10, "resto": 7, "time": int(T0),
                     "com": "it says buy eggs"},
                    {"no": 10, "resto": 7, "time": int(T0),
                     "com": "it says buy eggs again"})
        got = reads.thread("x", 7, 20)
        self.assertEqual([(p["no"], p["op"]) for p in got["posts"]],
                         [(7, True), (10, False)])
        self.assertNotIn("jane@example.com", json.dumps(got))

    def test_a_missing_thread_is_an_error(self):
        self.chan.route("GET", "/x/thread/5.json", {}, status=404)
        with self.assertRaises(hand.HandError):
            reads.thread("x", 5, 5)
        with self.assertRaises(hand.HandError):
            reads.thread("x", "-1", 5)


class SparksTest(Scratch):
    def setUp(self) -> None:
        super().setUp()
        self.catalog("x", *[op(n, com=f"premise number {n} about the lizard satellites", replies=n)
                            for n in range(1, 31)])
        self.catalog("lit", *[op(100 + n, com=f"theory {n}: every novel is one long apology", replies=n)
                              for n in range(1, 11)])

    def test_a_seed_makes_the_draw_repeatable_and_no_thread_comes_twice(self):
        one = reads.sparks("x,lit", 6, seed="run-1")
        two = reads.sparks("x,lit", 6, seed="run-1")
        self.assertEqual(one["sparks"], two["sparks"])
        self.assertEqual(len({s["id"] for s in one["sparks"]}), 6)
        self.assertEqual(one["seed"], "run-1")
        self.assertTrue(all(s["id"].startswith(("chan:x:", "chan:lit:")) for s in one["sparks"]))
        others = {tuple(s["id"] for s in reads.sparks("x,lit", 6, seed=f"run-{n}")["sparks"]) for n in range(2, 8)}
        self.assertGreater(len(others), 1)

    def test_each_board_is_read_once_however_many_sparks(self):
        reads.sparks("x,lit", 10, seed="a")
        reads.sparks("x,lit", 10, seed="b")
        self.assertEqual((self.reads("/x/catalog.json"), self.reads("/lit/catalog.json")), (1, 1))

    def test_a_board_that_cannot_be_read_is_named_and_the_rest_answer(self):
        self.chan.route("GET", "/sci/catalog.json", {"error": "down"}, status=503)
        got = reads.sparks("sci,lit", 3, seed="s")
        self.assertEqual(len(got["sparks"]), 3)
        self.assertTrue(got["unavailable"][0].startswith("/sci/"))
        with self.assertRaises(hand.HandError):
            reads.sparks("sci", 3, seed="s")

    def test_there_are_never_more_sparks_than_threads(self):
        self.assertEqual(len(reads.sparks("lit", 20, seed="s")["sparks"]), 10)
