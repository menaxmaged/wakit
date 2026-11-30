"""Tests on synthetic data only: sample exports, a fake iPhone backup, the CLI and GUI plumbing."""
import base64, contextlib, io, os, plistlib, sqlite3, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from wakit import adb_backup, cli, crypt, doctor, export_import, gui, ios_backup, to_ios  # noqa: E402

try:
    import cryptography  # noqa: F401  (optional: only `wakit crypt` needs it)
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

IOS_EXPORT = """\
[03/01/2024, 9:15:02 PM] Alex: ‎Messages and calls are end-to-end encrypted. Only people in this chat can read, listen to, or share them.
[03/01/2024, 9:15:10 PM] Alex: hey!
[03/01/2024, 9:16:00 PM] Sam: hi
how are you?
‎[03/01/2024, 9:17:30 PM] Sam: ‎<attached: 00000005-PHOTO-2024-01-03-21-17-30.jpg>
[03/01/2024, 9:18:00 PM] Alex: ‎This message was deleted.
"""
ANDROID_EXPORT = """\
1/3/24, 21:15 - Messages and calls are end-to-end encrypted. Only people in this chat can read, listen to, or share them.
1/3/24, 21:15 - Alex: hey!
1/3/24, 21:16 - Sam: hi
1/3/24, 21:17 - Sam: <Media omitted>
"""


def write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def pb_decode(b):
    """tiny protobuf reader for the blobs to_ios writes: {field: [values]}"""
    out, i = {}, 0
    while i < len(b):
        key, i = varint(b, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = varint(b, i)
        else:
            n, i = varint(b, i)
            v, i = b[i:i + n], i + n
        out.setdefault(f, []).append(v)
    return out


def varint(b, i):
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return r, i


class ExportParsing(unittest.TestCase):
    def test_ios_export(self):
        with tempfile.TemporaryDirectory() as d:
            msgs, fmt = export_import.parse_lines(write(os.path.join(d, "_chat.txt"), IOS_EXPORT))
        self.assertEqual(fmt, "ios")
        self.assertEqual({m["sender"] for m in msgs}, {"Alex", "Sam"})
        multi = [m for m in msgs if m["body"].startswith("hi")]
        self.assertEqual(multi[0]["body"], "hi\nhow are you?")  # continuation lines join the message

    def test_android_export(self):
        with tempfile.TemporaryDirectory() as d:
            msgs, fmt = export_import.parse_lines(write(os.path.join(d, "chat.txt"), ANDROID_EXPORT))
        self.assertEqual(fmt, "android")
        self.assertIn("hey!", [m["body"] for m in msgs])

    def test_system_lines(self):
        for line in ["Messages and calls are end-to-end encrypted.", "You blocked this person",
                     "Missed voice call", "Waiting for this message", "Sam is a contact."]:
            self.assertTrue(export_import.SYSTEM.search(line), line)
        self.assertFalse(export_import.SYSTEM.search("see you at the call center"))

    def test_date_order(self):
        msgs = [{"date": "25/12/2023"}, {"date": "03/01/2024"}]
        self.assertEqual(export_import.detect_date_order(msgs, "auto"), "dmy")
        self.assertEqual(export_import.detect_date_order([{"date": "12/25/23"}], "auto"), "mdy")


class IosBlobs(unittest.TestCase):
    def test_quote_blob(self):
        blob = to_ios.quote_blob({"key": "ABC123", "sender": "123@lid", "text": "hello"})
        d = pb_decode(blob)
        self.assertEqual(d[5], [b"ABC123"])
        self.assertEqual(d[6], [b"123@lid"])
        self.assertEqual(pb_decode(d[19][0])[1], [b"hello"])

    def test_push_blob(self):
        sent = pb_decode(base64.b64decode(to_ios.push_blob(1, 1700000000.5, "999@lid")))
        self.assertEqual(sent[1], [1700000000])
        self.assertEqual(sent[3], [b"999@lid"])
        got = pb_decode(base64.b64decode(to_ios.push_blob(0, 1700000000.5, "999@lid")))
        self.assertEqual(got[43], [1700000000500000])

    def test_file_id(self):
        # iOS names backup files sha1("<domain>-<path>")
        import hashlib
        rel = "Message/Media/1@lid/a/b/x.jpg"
        want = hashlib.sha1(f"{to_ios.DOMAIN}-{rel}".encode()).hexdigest()
        self.assertEqual(to_ios.file_id(rel), want)


def fake_backup(root, info_header=True):
    """a minimal unencrypted backup: Manifest.plist, Info.plist, Manifest.db with three file records"""
    os.makedirs(root)
    plistlib.dump({"IsEncrypted": False, "Lockdown": {"DeviceName": "Test iPhone", "ProductVersion": "18.0"}},
                  open(os.path.join(root, "Manifest.plist"), "wb"))
    info = plistlib.dumps({"Device Name": "Test iPhone", "Product Version": "18.0"})
    if not info_header:
        info = info.split(b"\n", 1)[1]  # like some third-party tools: no <?xml?> line
    open(os.path.join(root, "Info.plist"), "wb").write(info)
    man = sqlite3.connect(os.path.join(root, "Manifest.db"))
    man.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")

    def record(rel, size):
        return plistlib.dumps({"$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": plistlib.UID(1)},
                               "$objects": ["$null", {"Size": size, "Mode": 33188, "RelativePath": plistlib.UID(2),
                                                      "$class": plistlib.UID(3)}, rel,
                                            {"$classname": "MBFile", "$classes": ["MBFile", "NSObject"]}]},
                              fmt=plistlib.FMT_BINARY)

    for fid, rel, data, size in [("aa" + "0" * 38, "good.txt", b"hello", 5), ("bb" + "0" * 38, "wrong.txt", b"abc", 99),
                                 ("cc" + "0" * 38, "gone.txt", None, 4)]:
        if data is not None:
            os.makedirs(os.path.join(root, fid[:2]), exist_ok=True)
            open(os.path.join(root, fid[:2], fid), "wb").write(data)
        man.execute("INSERT INTO Files VALUES(?,?,?,1,?)", (fid, ios_backup.WA_SHARED, rel, record(rel, size)))
    man.commit()
    man.close()


class Backups(unittest.TestCase):
    def test_check_and_fix(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "backup")
            fake_backup(root, info_header=False)
            missing, wrong = ios_backup.check(root)
            self.assertEqual([r for _, _, r in missing], ["gone.txt"])
            self.assertIn((ios_backup.WA_SHARED, "wrong.txt"), wrong)
            self.assertTrue(any(d_ == "Info.plist" for d_, _ in wrong))
            ios_backup.check(root, fix=True)
            self.assertEqual(ios_backup.check(root), ([], []))
            self.assertEqual(ios_backup.manifest_info(root)["device"], "Test iPhone")

    def test_extract(self):
        with tempfile.TemporaryDirectory() as d:
            root, out = os.path.join(d, "backup"), os.path.join(d, "out")
            fake_backup(root)
            self.assertEqual(ios_backup.extract(root, out), 2)
            self.assertEqual(open(os.path.join(out, "good.txt"), "rb").read(), b"hello")

    def test_headerless_plist(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "Info.plist")
            open(p, "wb").write(plistlib.dumps({"a": 1}).split(b"\n", 1)[1])
            self.assertEqual(ios_backup.read_plist(p), {"a": 1})


def crypt15_template(iv=b"\x11" * 16):
    """the start of a .crypt15 file: [header length][0x01][protobuf {1: 0, 3: {1: iv}, 4: {1: "2.26.0"}}]"""
    pb = b"\x08\x00" + b"\x1a\x12\x0a\x10" + iv + b"\x22\x08\x0a\x062.26.0"
    return bytes([len(pb), 1]) + pb


@unittest.skipUnless(HAVE_CRYPTO, "needs the cryptography package")
class Crypt(unittest.TestCase):
    KEY = "00112233445566778899aabbccddeeff" * 2
    DB = b"SQLite format 3\x00" + bytes(range(256)) * 40

    def test_key_derivation_is_hkdf(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        want = HKDF(hashes.SHA256(), 32, salt=None, info=b"backup encryption").derive(bytes.fromhex(self.KEY))
        self.assertEqual(crypt.load_key(self.KEY, "crypt15"), want)
        spaced = " ".join(self.KEY[i:i + 4] for i in range(0, 64, 4))  # as WhatsApp shows it
        self.assertEqual(crypt.load_key(spaced, "crypt15"), want)

    def test_crypt15_round_trip(self):
        key = crypt.load_key(self.KEY, "crypt15")
        packing = {"md5": True, "zip": None}
        first = crypt.encrypt(self.DB, key, crypt15_template() + b"\x00" * 48, packing)
        head = crypt.parse(first)
        self.assertEqual(head["kind"], "crypt15")
        self.assertEqual(head["version"], "2.26.0")
        self.assertNotEqual(head["iv"], b"\x11" * 16)  # a fresh IV every time
        self.assertEqual(crypt.decrypt(first, key, head), (self.DB, packing))
        again = crypt.encrypt(self.DB, key, first, packing)
        self.assertNotEqual(crypt.parse(again)["iv"], head["iv"])
        self.assertEqual(crypt.decrypt(again, key, crypt.parse(again))[0], self.DB)

    def test_zip_and_tag_only_packing(self):
        key = crypt.load_key(self.KEY, "crypt15")
        packing = {"md5": False, "zip": "stickers.db"}
        out = crypt.encrypt(self.DB, key, crypt15_template() + b"\x00" * 48, packing)
        self.assertEqual(crypt.decrypt(out, key, crypt.parse(out)), (self.DB, packing))

    def test_wrong_key(self):
        out = crypt.encrypt(self.DB, crypt.load_key(self.KEY, "crypt15"), crypt15_template() + b"\x00" * 48,
                            {"md5": True, "zip": None})
        with self.assertRaises(SystemExit):
            crypt.decrypt(out, crypt.load_key("ff" * 32, "crypt15"), crypt.parse(out))


def layout_db(kind, drop=None, skip_tables=()):
    """an empty database with exactly the tables/columns doctor expects (minus `drop` = (table, column))"""
    con = sqlite3.connect(":memory:")
    for table, cols in doctor.LAYOUTS[kind].items():
        if table in skip_tables:
            continue
        keep = [c for c in cols if (table, c) != drop]
        quoted = ", ".join('"%s"' % c for c in keep)
        con.execute(f'CREATE TABLE "{table}" ({quoted})')
    return con


class Doctor(unittest.TestCase):
    def test_known_layouts_pass(self):
        for kind in doctor.LAYOUTS:
            found, have = doctor.detect(layout_db(kind))
            self.assertEqual(found, kind)
            self.assertEqual(doctor.missing(have, kind), [])
            doctor.require(layout_db(kind), kind)  # does not exit

    def test_missing_column_is_refused(self):
        con = layout_db("android", drop=("message", "view_mode"))
        self.assertEqual(doctor.missing(doctor.detect(con)[1], "android"), [("message", ["view_mode"])])
        with self.assertRaises(SystemExit) as e:
            doctor.require(con, "android")
        self.assertIn("view_mode", str(e.exception))

    def test_backup_without_search_index_is_fine(self):
        # .crypt14/.crypt15 backups leave out message_ftsv2; the app rebuilds it after a restore
        con = layout_db("android", skip_tables=("message_ftsv2",))
        self.assertEqual(doctor.missing(doctor.detect(con)[1], "android"), [])

    def test_wrong_kind_is_refused(self):
        with self.assertRaises(SystemExit):
            doctor.require(layout_db("ios"), "android")


def android_db(path):
    """an Android msgstore.db with the tables/columns wakit uses; _id and jid_map.lid_row_id are real row ids"""
    con = sqlite3.connect(path)
    for table, cols in doctor.LAYOUTS["android"].items():
        if table in doctor.OPTIONAL:
            continue
        pk = "lid_row_id" if table == "jid_map" else "_id"
        defs = ['"%s" INTEGER PRIMARY KEY' % c if c == pk else '"%s"' % c for c in cols]
        if table == "jid_map":
            defs.append("sort_id INTEGER")
        con.execute(f'CREATE TABLE "{table}" ({", ".join(defs)})')
    return con


def iphone_folder(root, chats, lid_pairs=()):
    """an extracted iPhone WhatsApp folder: ChatStorage.sqlite with one text per chat, and LID.sqlite"""
    os.makedirs(root)
    con = layout_db("ios")
    for pk, (jid, name) in enumerate(chats, 1):
        con.execute("INSERT INTO ZWACHATSESSION(Z_PK, ZCONTACTJID, ZPARTNERNAME, ZSESSIONTYPE, ZHIDDEN) "
                    "VALUES(?,?,?,0,0)", (pk, jid, name))
        con.execute("INSERT INTO ZWAMESSAGE(Z_PK, ZCHATSESSION, ZISFROMME, ZMESSAGEDATE, ZMESSAGETYPE, ZTEXT, "
                    "ZSTANZAID) VALUES(?,?,0,?,0,?,?)", (pk, pk, 700000000 + pk * 60, f"hi from {name} {pk}",
                                                         f"KEY{pk:04d}"))
    con.commit()
    con.execute("VACUUM INTO ?", (os.path.join(root, "ChatStorage.sqlite"),))
    lid = sqlite3.connect(os.path.join(root, "LID.sqlite"))
    lid.execute("CREATE TABLE ZWAPHONENUMBERLIDPAIR (Z_PK INTEGER PRIMARY KEY, ZPHONENUMBER, ZLID)")
    lid.executemany("INSERT INTO ZWAPHONENUMBERLIDPAIR(ZPHONENUMBER, ZLID) VALUES(?,?)", lid_pairs)
    lid.commit()
    lid.close()


class FromIosLid(unittest.TestCase):
    """current WhatsApp opens a 1:1 chat by @lid; history under the phone-number id opens empty (#1)"""
    ALEX, SAM, KIM, LEE, MAX = (f"1555123000{i}@s.whatsapp.net" for i in range(1, 6))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "msgstore.db")
        con = android_db(self.db)
        jids = [(self.ALEX, "s.whatsapp.net", 0), ("900001@lid", "lid", 18), (self.MAX, "s.whatsapp.net", 0)]
        for i, (raw, server, jtype) in enumerate(jids, 1):
            con.execute("INSERT INTO jid(_id, user, server, agent, device, type, raw_string) VALUES(?,?,?,0,0,?,?)",
                        (i, raw.split("@")[0], server, jtype, raw))
        con.execute("INSERT INTO jid_map(lid_row_id, jid_row_id, sort_id) VALUES(2, 1, 7)")  # Alex, known to the app
        con.execute("INSERT INTO chat(_id, jid_row_id, account_jid_row_id, hidden) VALUES(1, 2, 2, 0)")  # Alex, @lid
        con.execute("INSERT INTO chat(_id, jid_row_id, account_jid_row_id, hidden) VALUES(2, 3, 3, 0)")  # Max, old id
        con.commit()
        con.close()
        self.ios = os.path.join(self.tmp.name, "ios")
        iphone_folder(self.ios, [(self.ALEX, "Alex"), (self.SAM, "Sam"), (self.KIM, "Kim"), (self.LEE, "Lee"),
                                 ("900004@lid", "Lee"), (self.MAX, "Max")],
                      lid_pairs=[("+15551230002", "900002"), ("15551230004", "900004@lid"), ("15551230005", "900005")])

    def run_from_ios(self, *extra):
        from wakit import from_ios
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            from_ios.main(["--db", self.db, "--backup", self.ios, "--media-out", os.path.join(self.tmp.name, "m"),
                           *extra])
        return out.getvalue()

    def chats(self):
        con = sqlite3.connect(self.db)
        rows = con.execute("SELECT j.raw_string, c.jid_row_id = c.account_jid_row_id, "
                           "(SELECT group_concat(text_data, '|') FROM message WHERE chat_row_id = c._id) "
                           "FROM chat c JOIN jid j ON j._id = c.jid_row_id").fetchall()
        maps = dict(con.execute("SELECT lj.raw_string, pj.raw_string FROM jid_map m JOIN jid lj ON lj._id = "
                                "m.lid_row_id JOIN jid pj ON pj._id = m.jid_row_id"))
        con.close()
        return {raw: (same, set((texts or "").split("|")) - {""}) for raw, same, texts in rows}, maps

    def test_one_to_one_chats_land_on_their_lid(self):
        out = self.run_from_ios("--apply")
        chats, maps = self.chats()
        self.assertEqual(chats["900001@lid"], (1, {"hi from Alex 1"}))  # via the app's own jid_map
        self.assertEqual(chats["900002@lid"], (1, {"hi from Sam 2"}))  # via the iPhone's LID.sqlite: new chat
        self.assertEqual(chats["900004@lid"], (1, {"hi from Lee 4", "hi from Lee 5"}))  # both iPhone chats, merged
        self.assertEqual(chats[self.KIM], (1, {"hi from Kim 3"}))  # no @lid known: phone-number id as before
        self.assertEqual(chats[self.MAX], (1, {"hi from Max 6"}))  # the app's existing chat for him, not a second one
        for gone in (self.ALEX, self.SAM, self.LEE, "900005@lid"):
            self.assertNotIn(gone, chats)
        self.assertEqual(maps["900002@lid"], self.SAM)  # new lids are tied to the number, as the app does
        self.assertEqual(maps["900004@lid"], self.LEE)
        self.assertEqual(maps["900001@lid"], self.ALEX)  # the app's own row is left alone
        self.assertIn("lid:    4 1:1 chats moved from their phone-number id to their @lid (1 via this db's jid_map, "
                      "3 via the iPhone's own pairs; 3 jid_map rows added)", out)
        self.assertIn("lid:    1 1:1 chats have no known @lid", out)

    def test_dry_run_changes_nothing(self):
        before = open(self.db, "rb").read()
        out = self.run_from_ios()
        self.assertIn("dry run - nothing written", out)
        self.assertEqual(open(self.db, "rb").read(), before)

    def test_iphone_lids_tolerates_missing_or_unknown_tables(self):
        from wakit import from_ios
        self.assertEqual(from_ios.iphone_lids(self.tmp.name), {})  # no LID.sqlite / ContactsV2.sqlite here
        open(os.path.join(self.tmp.name, "LID.sqlite"), "wb").close()  # empty file: no such table
        self.assertEqual(from_ios.iphone_lids(self.tmp.name), {})
        self.assertEqual(from_ios.iphone_lids(self.ios)[self.SAM], "900002@lid")  # "+" and "@lid" forms read


def wa_tar(db=b"SQLite format 3\x00" + b"\x00" * 100, extra=()):
    """a tar laid out like `adb backup` of WhatsApp: _manifest first, then the app's folders"""
    files = [("apps/com.whatsapp/_manifest", b"1\ncom.whatsapp\n231000\n"),
             ("apps/com.whatsapp/db/msgstore.db", db), ("apps/com.whatsapp/db/msgstore.db-wal", b"stale wal"),
             ("apps/com.whatsapp/f/key", b"k" * 158), ("apps/com.whatsapp/sp/prefs.xml", b"<map/>"), *extra]
    items = []
    for name, data in files:
        info = adb_backup.tarfile.TarInfo(name)
        info.mode, info.mtime = 0o600, 1700000000
        items.append((info, data))
    return adb_backup.build_tar(items)


def real_db(path, rows=1):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS message (_id INTEGER PRIMARY KEY, text_data TEXT)")
    con.executemany("INSERT INTO message (text_data) VALUES (?)", [("hi",)] * rows)
    con.commit()
    con.close()
    return open(path, "rb").read()


FAKE_ADB = r"""#!%(python)s
# a pretend phone for the adb-backup tests: state in $FAKE_ADB_STATE (json), every call logged
import json, os, sys
st_path = os.environ["FAKE_ADB_STATE"]
st = json.load(open(st_path))
args = sys.argv[1:]
st["log"].append(args)
out, code = "", 0
def dumpsys():
    app = st["installed"]
    if not app:
        return ""
    flags = "HAS_CODE ALLOW_CLEAR_USER_DATA" + (" ALLOW_BACKUP" if app == "legacy" else "")
    target = 17 if app == "legacy" else 34
    code = 451 if app == "legacy" else 231000
    return ("Packages:\n  Package [com.whatsapp] (abc):\n    versionCode=%%d minSdk=9 targetSdk=%%d\n"
            "    versionName=%%s\n    flags=[ %%s ]\n" %% (code, target, "2.11.431" if app == "legacy" else "2.26.1", flags))
if args[0] == "get-state":
    out = "device"
elif args[0] == "shell":
    cmd = args[1]
    if cmd.startswith("getprop ro.build.version.sdk"):
        out = str(st["sdk"])
    elif cmd.startswith("getprop"):
        out = "Fake"
    elif cmd.startswith("dumpsys package"):
        out = dumpsys()
    elif cmd.startswith("pm path"):
        out = "package:/data/app/w/base.apk\npackage:/data/app/w/split_config.arm64_v8a.apk\n" if st["installed"] else ""
    elif cmd.startswith("pm uninstall -k"):
        st["installed"], out = None, "Success"
elif args[0] == "pull":
    open(args[2], "wb").write(b"APK" + args[1].encode())
elif args[0] in ("install", "install-multiple"):
    if args[0] == "install" and st["refuse_downgrade"]:
        out, code = "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]", 1
    else:
        st["installed"], out = ("current" if args[0] == "install-multiple" else "legacy"), "Success"
elif args[0] == "backup":
    open(args[2], "wb").write(open(st["backup_from"], "rb").read())
elif args[0] == "restore":
    st["restored"] = open(args[1], "rb").read().hex()
json.dump(st, open(st_path, "w"))
print(out)
sys.exit(code)
"""


class AdbBackupFile(unittest.TestCase):
    def test_round_trip_plain_and_password(self):
        tar = wa_tar()
        for pw in (None, "pässword"):
            if pw and not HAVE_CRYPTO:
                continue
            for compressed in (True, False):
                head, back = adb_backup.read_ab(adb_backup.write_ab(tar, 5, compressed, pw), pw)
                self.assertEqual(back, tar)
                self.assertEqual((head["encrypted"], head["compressed"]), (bool(pw), compressed))

    @unittest.skipUnless(HAVE_CRYPTO, "needs cryptography")
    def test_wrong_or_missing_password(self):
        out = adb_backup.write_ab(wa_tar(), 5, True, "right")
        for pw in ("wrong", None):
            with self.assertRaises(SystemExit):
                adb_backup.read_ab(out, pw)

    def test_keys_match_java(self):
        # computed with the JDK's PBKDF2WithHmacSHA1, the way Android does it: the master key goes in as a char[]
        # of signed bytes (0x80.. become U+FF80..), the password as its UTF-8 bytes
        mk, salt = bytes(range(0x70, 0x90)), b"\xab" * 64
        self.assertEqual(adb_backup._checksum(mk, salt, 10000, 5).hex(),
                         "6f08cb32c7058efdc2bf1688f660747c23300d274816cede7f00823a4a85249b")
        self.assertEqual(adb_backup.hashlib.pbkdf2_hmac("sha1", adb_backup._pw_bytes("pässwörd", 5), salt, 10000, 32).hex(),
                         "5f2cf59d35b2539fe63b776fd0a65061b2d5ea60cd9ca4e1dfb9305d5a994733")

    def test_repack_swaps_db_and_drops_stale_wal(self):
        items = adb_backup.members(wa_tar())
        new, dropped = adb_backup.repack(items, "com.whatsapp", {"msgstore.db": b"NEW"})
        self.assertEqual(dropped, ["msgstore.db-wal"])
        self.assertEqual([m.name for m, _ in new][0], "apps/com.whatsapp/_manifest")  # order kept
        self.assertEqual(adb_backup.find(new, "com.whatsapp", "db/msgstore.db")[1], b"NEW")
        self.assertEqual(adb_backup.find(new, "com.whatsapp", "f/key")[1], b"k" * 158)
        with self.assertRaises(SystemExit):
            adb_backup.repack(items, "com.whatsapp", {"wa.db": b"x"})  # not in the backup

    def test_dumpsys_and_verdict(self):
        text = ("Packages:\n  Package [com.whatsapp] (1):\n    versionCode=231 minSdk=21 targetSdk=34\n"
                "    versionName=2.26.1\n    flags=[ HAS_CODE ALLOW_CLEAR_USER_DATA ]\n"
                "  Package [com.other] (2):\n    flags=[ ALLOW_BACKUP ]\n")
        info = adb_backup.parse_dumpsys(text, "com.whatsapp")
        self.assertEqual((info["version"], info["code"], info["target"]), ("2.26.1", 231, 34))
        self.assertNotIn("ALLOW_BACKUP", info["flags"])  # com.other's flags don't leak in
        self.assertFalse(adb_backup.verdict(30, info)[0])
        info["flags"].add("ALLOW_BACKUP")
        self.assertFalse(adb_backup.verdict(31, info)[0])  # Android 12 leaves out apps targeting 31+
        self.assertTrue(adb_backup.verdict(30, info)[0])
        self.assertIsNone(adb_backup.parse_dumpsys(text, "com.whatsapp.w4b"))


class AdbBackupPhone(unittest.TestCase):
    """the whole no-root round trip against a pretend phone"""

    def setUp(self):
        import json
        self.tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        adb = os.path.join(bin_dir, "adb")
        write(adb, FAKE_ADB % {"python": sys.executable})
        os.chmod(adb, 0o755)
        db = real_db(os.path.join(self.tmp, "orig.db"))
        self.ab = os.path.join(self.tmp, "phone.ab")
        open(self.ab, "wb").write(adb_backup.write_ab(wa_tar(db)))
        self.state = os.path.join(self.tmp, "state.json")
        json.dump({"log": [], "sdk": 30, "installed": "current", "refuse_downgrade": False, "backup_from": self.ab},
                  open(self.state, "w"))
        self.env = {k: os.environ.get(k) for k in ("PATH", "FAKE_ADB_STATE")}
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
        os.environ["FAKE_ADB_STATE"] = self.state

    def tearDown(self):
        import shutil
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp)

    def st(self):
        import json
        return json.load(open(self.state))

    def run_cmd(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                adb_backup.main(list(argv))
                code = 0
            except SystemExit as e:
                code, msg = e.code, e.code
                if isinstance(msg, str):
                    buf.write(msg)
        return code, buf.getvalue()

    def test_refused_downgrade_puts_whatsapp_back(self):
        import json
        s = self.st()
        s["refuse_downgrade"] = True
        json.dump(s, open(self.state, "w"))
        apk = write(os.path.join(self.tmp, "old.apk"), "old")
        code, out = self.run_cmd("downgrade", "--apk", apk, "--save-to", os.path.join(self.tmp, "apks"), "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("WhatsApp is back", out)
        self.assertEqual(self.st()["installed"], "current")
        self.assertEqual(self.st()["log"][-1][0], "install-multiple")  # base + split reinstalled together

    def test_downgrade_needs_yes(self):
        apk = write(os.path.join(self.tmp, "old.apk"), "old")
        code, _ = self.run_cmd("downgrade", "--apk", apk, "--save-to", os.path.join(self.tmp, "apks"))
        self.assertNotEqual(code, 0)
        self.assertEqual(self.st()["installed"], "current")
        self.assertFalse(any(c[0] == "install" or "uninstall" in " ".join(c) for c in self.st()["log"]))

    def test_full_round_trip(self):
        d = self.tmp
        code, out = self.run_cmd("info")
        self.assertIn("leaves WhatsApp out", out)
        apk = write(os.path.join(d, "old.apk"), "old")
        code, out = self.run_cmd("downgrade", "--apk", apk, "--save-to", os.path.join(d, "apks"), "--yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.st()["installed"], "legacy")
        self.assertEqual(sorted(os.listdir(os.path.join(d, "apks"))),
                         ["base.apk", "split_config.arm64_v8a.apk", "wakit-saved.txt"])
        code, out = self.run_cmd("backup", "--out", os.path.join(d, "wa.ab"))
        self.assertEqual(code, 0, out)
        code, out = self.run_cmd("extract", "--in", os.path.join(d, "wa.ab"), "--out", os.path.join(d, "phone"))
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(os.listdir(os.path.join(d, "phone"))), ["key", "msgstore.db"])
        real_db(os.path.join(d, "phone", "msgstore.db"), rows=4)  # "edit" it
        code, out = self.run_cmd("pack", "--in", os.path.join(d, "wa.ab"), "--db", os.path.join(d, "phone", "msgstore.db"),
                                 "--out", os.path.join(d, "new.ab"))
        self.assertEqual(code, 0, out)
        self.assertIn("dropped stale msgstore.db-wal", out)
        code, out = self.run_cmd("restore", "--in", os.path.join(d, "new.ab"))
        self.assertNotEqual(code, 0)  # needs --yes
        code, out = self.run_cmd("restore", "--in", os.path.join(d, "new.ab"), "--yes")
        self.assertEqual(code, 0, out)
        _, items = adb_backup.read_ab(bytes.fromhex(self.st()["restored"]))
        restored = adb_backup.find(adb_backup.members(items), "com.whatsapp", "db/msgstore.db")[1]
        p = os.path.join(d, "check.db")
        open(p, "wb").write(restored)
        self.assertEqual(sqlite3.connect(p).execute("SELECT count(*) FROM message").fetchone()[0], 5)
        code, out = self.run_cmd("upgrade", "--apks", os.path.join(d, "apks"), "--no-launch")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.st()["installed"], "current")

    def test_restore_refused_by_current_whatsapp(self):
        code, out = self.run_cmd("restore", "--in", self.ab, "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("would ignore the restore", out)
        self.assertFalse(any(c[0] == "restore" for c in self.st()["log"]))

    def test_doctor_reads_ab(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            doctor.main(["--path", self.ab])
        self.assertIn("Android adb backup", buf.getvalue())
        self.assertIn("databases: msgstore.db", buf.getvalue())


class Plumbing(unittest.TestCase):
    def test_every_command_builds(self):
        for name in cli.COMMANDS:
            self.assertTrue(cli.module(name).build_parser().format_help())

    def test_usage(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main([])
        for name in cli.COMMANDS:
            self.assertIn(name, buf.getvalue())

    def test_app_bundles_every_command(self):
        # cli.py imports commands by name, so the PyInstaller spec must list each module
        import re
        spec = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging",
                                 "wakit.spec")).read()
        listed = set(re.findall(r'"wakit\.(\w+)"', spec))
        self.assertEqual({m for m, _, _ in cli.COMMANDS.values()} - listed, set())

    def test_closed_pipe_is_quiet(self):
        import subprocess
        src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        p = subprocess.Popen([sys.executable, "-m", "wakit"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env={**os.environ, "PYTHONPATH": src})
        p.stdout.close()  # like `wakit | head -0`
        self.assertNotIn(b"Traceback", p.stderr.read())
        p.stderr.close()
        p.wait()

    def test_gui_schema_and_argv(self):
        s = gui.schema()
        names = {c["name"] for c in s["commands"]}
        self.assertIn("to-ios", names)
        self.assertNotIn("gui", names)
        argv = gui.build_argv({"cmd": "import", "serial": "1.2.3.4:5555",
                               "args": {"db": "~/m.db", "export": "chat.zip", "contact": "Alex", "apply": True}})
        self.assertEqual(argv[:3], ["--serial", "1.2.3.4:5555", "import"])
        self.assertIn(os.path.expanduser("~/m.db"), argv)
        self.assertIn("--apply", argv)
        # options left empty fall back to the command's own defaults
        self.assertEqual(gui.build_argv({"cmd": "device", "sub": "pull", "args": {"out": "x"}}),
                         ["device", "pull", "--out", "x"])
        self.assertEqual(gui.build_argv({"cmd": "device", "sub": "info", "args": {"package": "com.whatsapp.w4b"}}),
                         ["device", "--package", "com.whatsapp.w4b", "info"])
        with self.assertRaises(ValueError):
            gui.build_argv({"cmd": "import", "args": {}})

    def test_gui_device_status_parsing(self):
        text = ("* daemon started successfully\nList of devices attached\n"
                "R58M123 device usb:1-1 product:beyond1 model:SM_G973F device:beyond1 transport_id:1\n"
                "192.168.1.20:5555 unauthorized transport_id:2\n\n")
        self.assertEqual(gui.parse_adb_devices(text), [
            {"serial": "R58M123", "state": "device", "model": "SM G973F"},
            {"serial": "192.168.1.20:5555", "state": "unauthorized", "model": ""}])

    def test_gui_knows_adb_backup(self):
        cmd = next(c for c in gui.schema()["commands"] if c["name"] == "adb-backup")
        self.assertEqual([s["name"] for s in cmd["subcommands"]],
                         ["info", "downgrade", "backup", "extract", "pack", "restore", "upgrade"])
        argv = gui.build_argv({"cmd": "adb-backup", "sub": "pack",
                               "args": {"input": "~/w.ab", "db": "~/m.db", "out": "~/n.ab", "yes": True}})
        self.assertEqual(argv, ["adb-backup", "pack", "--in", os.path.expanduser("~/w.ab"), "--db",
                                os.path.expanduser("~/m.db"), "--out", os.path.expanduser("~/n.ab")])


if __name__ == "__main__":
    unittest.main()
