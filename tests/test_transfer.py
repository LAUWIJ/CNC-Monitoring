import os
import time

import pytest

from machine_monitor.store import Store
from machine_monitor.transfer import FanucFiles, TransferService, base_name


def _svc(tmp_path, **mextra):
    st = Store(str(tmp_path / "t.db"))
    m = {"id": "f1", "name": "F", "control": "simulator", "flavor": "fanuc", **mextra}
    st.register_machine("f1", "F", "simulator")
    return TransferService([m], st, str(tmp_path), mextra.pop("_settings", {})), st


def _wait(svc, jid):
    for _ in range(100):
        j = svc.job(jid)
        if j["state"] != "running":
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def _upload(svc, data=b"O1234\nG0X0\nM30\n"):
    p = svc.new_upload_path()
    with open(p, "wb") as f:
        f.write(data)
    return p


def test_base_name_normalises_paths_and_o_numbers():
    assert base_name("//CNC_MEM/USER/PATH1/O0123") == "O123"
    assert base_name("TNC:\\nc_prog\\Clean_Vise.h") == "CLEAN_VISE.H"
    assert base_name("Sinumerik/FileSystem/Part Program/A.MPF") == "A.MPF"


def test_send_new_then_exists_then_replace_keeps_backup(tmp_path):
    svc, st = _svc(tmp_path)
    folder = "//CNC_MEM/USER/PATH1/"
    j = _wait(svc, svc.start_send("f1", folder, "O5555", _upload(svc))["id"])
    assert j["state"] == "done"
    j = _wait(svc, svc.start_send("f1", folder, "O5555", _upload(svc, b"O5555\nNEW\n"))["id"])
    assert j["state"] == "exists"
    j = _wait(svc, svc.replace(j["id"])["id"])
    assert j["state"] == "done" and j["backup"]
    assert os.listdir(tmp_path / "transfer_backup" / "f1")
    h = st.transfers("f1")
    assert [r["result"] for r in h] == ["ok", "ok"] and h[0]["detail"] == "replaced"


def test_protected_and_in_use_programs_are_refused(tmp_path):
    svc, st = _svc(tmp_path)
    with pytest.raises(ValueError, match="protected"):
        svc.start_send("f1", "//CNC_MEM/USER/PATH1/", "O9022", _upload(svc))
    st.update_live("f1", {"state": "RUNNING", "program": "O1001", "current_program": "O1001"}, False)
    with pytest.raises(ValueError, match="running"):
        svc.start_send("f1", "//CNC_MEM/USER/PATH1/", "O1001", _upload(svc))
    assert st.transfers("f1")[0]["result"] == "refused"


def test_send_off_and_pin(tmp_path):
    svc, _ = _svc(tmp_path, transfer="read")
    assert svc.info("f1")["send"] is False
    with pytest.raises(ValueError, match="switched off"):
        svc.start_send("f1", "//CF_TEXT/", "A.NC", _upload(svc))
    svc2, _ = _svc(tmp_path / "b")
    svc2.pin = "1234"
    with pytest.raises(PermissionError):
        svc2.start_send("f1", "//CF_TEXT/", "A.NC", _upload(svc2), pin="0000")
    j = _wait(svc2, svc2.start_send("f1", "//CF_TEXT/", "A.NC", _upload(svc2), pin="1234")["id"])
    assert j["state"] == "done"


def test_fetch_from_memory_card(tmp_path):
    svc, _ = _svc(tmp_path)
    names = [e["name"] for e in svc.list("f1", "//CF_TEXT/")]
    assert "BIGPART.NC" in names
    j = _wait(svc, svc.start_fetch("f1", "//CF_TEXT/BIGPART.NC")["id"])
    fp, name = svc.job_file(j["id"])
    assert name == "BIGPART.NC" and open(fp, "rb").read().startswith(b"%")


def test_fanuc_download_format():
    out = FanucFiles.prepare(b"%\r\nO0012 (OLD NAME)\r\nG0X0\r\nM30\r\n%\r\n", "O1234")
    assert out == b"\nO1234 (OLD NAME)\nG0X0\nM30\n%"
    out = FanucFiles.prepare(b"G0X0\nM30\n", "BIGPART.NC")
    assert out.startswith(b"\n<BIGPART.NC>\nG0X0") and out.endswith(b"%")


def test_heidenhain_folders_reported_as_files_open_as_folders():
    from machine_monitor.transfer import HeidenhainFiles

    class E:
        def __init__(self, name, size, d=False):
            self.name, self.size, self.is_directory, self.is_drive = name, size, d, False

    class Con:
        dirs = {"TNC:\\", "TNC:\\PROGRAM\\", "TNC:\\nc_prog\\"}
        cwd = "TNC:\\"

        def change_directory(self, p):
            if p in self.dirs:
                self.cwd = p
                return True
            return False

        def directory_content(self):
            return [E("PROGRAM", 4096), E("nc_prog", 4096), E("Ballbar.h", 341), E("README", 120)]

    h = HeidenhainFiles({"host": "x"})
    h.con = Con()
    got = {e["name"]: e["dir"] for e in h.list("TNC:\\")}
    assert got == {"PROGRAM": True, "nc_prog": True, "Ballbar.h": False, "README": False}


def test_program_folder_from_selected_program():
    pf = TransferService.program_folder
    assert pf("heidenhain", "TNC:\\PROGRAM\\PART_1190_OP10.h") == "TNC:\\PROGRAM\\"
    assert pf("fanuc", "//CF_TEXT/BIGPART.NC") == "//CF_TEXT/"
    assert pf("fanuc", "O1234") is None
    assert pf("siemens", "/_N_MPF_DIR/_N_PART_MPF") == "Sinumerik/FileSystem/Part Program/"
    assert pf("siemens", "/_N_WKS_DIR/_N_HOUSING_WPD/_N_A_MPF") == "Sinumerik/FileSystem/Work Pieces/HOUSING.WPD/"


def test_roots_open_at_program_folder(tmp_path):
    svc, st = _svc(tmp_path)
    st.update_live("f1", {"state": "RUNNING", "program_path": "//CF_TEXT/BIGPART.NC"}, False)
    roots = svc.roots("f1")
    assert [r["label"] for r in roots] == ["CNC memory", "Memory card"]      # no extra button on Fanuc
    assert roots[1].get("default") is True


def test_backups_are_limited(tmp_path):
    svc, _ = _svc(tmp_path)
    svc.backup_keep, svc.backup_days, svc.backup_max = 2, 30, 10_000
    d = tmp_path / "transfer_backup" / "f1"
    d.mkdir(parents=True)
    now = time.time()
    for i, (name, age, size) in enumerate([("O1234", 0, 100), ("O1234", 60, 100), ("O1234", 120, 100),
                                           ("O5555", 40 * 86400, 100), ("BIG.NC", 10, 20_000)]):
        p = d / f"2026111{i}-00000{i}_{name}"
        p.write_bytes(b"x" * size)
        os.utime(p, (now - age, now - age))
    assert svc.prune_backups() == 3          # 3rd O1234, 40-day-old O5555, BIG.NC over the size cap
    left = sorted(f.split("_", 1)[1] for f in os.listdir(d))
    assert left == ["O1234", "O1234"]


def test_fanuc_roots_follow_the_drives_the_control_reports():
    from machine_monitor.transfer import FanucFiles

    f = FanucFiles({"host": "x"})
    f.drives = lambda: ["CNC_MEM", "DATA", "CF_TEXT"]
    roots = f.roots()
    assert [(r["path"], r["label"]) for r in roots] == [
        ("//CNC_MEM/USER/PATH1/", "CNC memory"), ("//CF_TEXT/", "Memory card"), ("//DATA/", "Data server")]
    f.drives = lambda: ["CNC_MEM", "XYZ"]
    assert [r["label"] for r in f.roots()] == ["CNC memory", "XYZ"]
    # drive names the control doesn't report are NEVER opened (that crashed a 0i-D, SYS_ALM198)
    opened = []
    f.list = lambda path: opened.append(path) or []
    f.drives = lambda: ["CNC_MEM"]
    assert [r["path"] for r in f.roots()] == ["//CNC_MEM/USER/PATH1/"] and opened == []


def test_fanuc_transfer_is_off_unless_switched_on():
    assert not TransferService.supported({"control": "fanuc"})
    assert TransferService.supported({"control": "fanuc", "transfer": "read"})
    assert TransferService.supported({"control": "fanuc", "transfer": "send"})


def test_drives_seen_before_stay_listed_when_they_disappear(tmp_path):
    svc, _ = _svc(tmp_path)
    a = svc._remember_roots("f1", [{"path": "//CNC_MEM/USER/PATH1/", "label": "CNC memory", "note": ""},
                                   {"path": "//CF_TEXT/", "label": "Memory card", "note": ""}])
    assert all(r["available"] for r in a)
    b = svc._remember_roots("f1", [{"path": "//CNC_MEM/USER/PATH1/", "label": "CNC memory", "note": ""}])
    assert [(r["label"], r["available"]) for r in b] == [("CNC memory", True), ("Memory card", False)]
    svc2, _ = _svc(tmp_path)                                    # survives a restart of the monitor
    c = svc2._remember_roots("f1", [{"path": "//CNC_MEM/USER/PATH1/", "label": "CNC memory", "note": ""}])
    assert c[-1]["label"] == "Memory card" and c[-1]["available"] is False


def test_siemens_listing_skips_methods_and_tells_files_from_folders():
    import types
    from machine_monitor.transfer import SiemensFiles
    try:
        from asyncua import ua
        OBJ, METH = ua.NodeClass.Object, ua.NodeClass.Method
    except ImportError:                                   # asyncua not installed here: fake the enum
        ua = types.SimpleNamespace(NodeClass=types.SimpleNamespace(Object=1, Method=4))
        import sys
        sys.modules["asyncua"] = types.SimpleNamespace(ua=ua)
        OBJ, METH = 1, 4

    class N:
        def __init__(self, name, cls=OBJ, kids=(), typ=999):
            self.name, self.cls, self.kids, self.typ = name, cls, list(kids), typ

        def read_browse_name(self):
            return types.SimpleNamespace(Name=self.name)

        def read_node_class(self):
            return self.cls

        def read_type_definition(self):
            return types.SimpleNamespace(Identifier=self.typ)

        def get_children(self):
            return self.kids

        def get_child(self, path):
            for k in self.kids:
                if k.name == path[0].split(":")[-1]:
                    return types.SimpleNamespace(read_value=lambda: 1234)
            raise KeyError(path)

    file_kids = [N("Open", METH), N("Read", METH), N("Close", METH), N("Size", 2)]
    dir_kids = [N("CreateFile", METH), N("CreateDirectory", METH), N("Delete", METH), N("MoveOrCopy", METH)]
    folder = N("3D", kids=[N("5701004.MPF", kids=file_kids), N("MEASURE_LOG.TXT", kids=file_kids),
                           N("SUB.WPD", kids=dir_kids)] + dir_kids)
    s = SiemensFiles({"host": "x"})
    s._node = lambda path: folder
    got = {e["name"]: e["dir"] for e in s.list("Sinumerik/FileSystem/Work Pieces/3D/")}
    assert got == {"5701004.MPF": False, "MEASURE_LOG.TXT": False, "SUB.WPD": True}


def test_siemens_fetch_uses_standard_open_read_close(tmp_path):
    import sys
    import types
    from machine_monitor.transfer import SiemensFiles
    try:
        import asyncua  # noqa: F401  (real library: nothing to fake)
        real = hasattr(sys.modules["asyncua"], "__file__")
    except ImportError:
        real = False
    if not real:                      # asyncua not installed here: a minimal stand-in for ua.Variant & co
        ua = types.SimpleNamespace(NodeClass=types.SimpleNamespace(Object=1, Method=4),
                                   NodeId=type("NodeId", (), {}),
                                   Variant=lambda v, t=None: types.SimpleNamespace(Value=v),
                                   VariantType=types.SimpleNamespace(Byte=1, UInt32=2, Int32=3, String=4,
                                                                     Boolean=5, ByteString=6))
        sys.modules["asyncua"] = types.SimpleNamespace(ua=ua)
    data = b"%_N_WARMLOOP_MPF\nG0 X0\nM30\n" * 2000
    calls = []

    class M:
        def __init__(self, name):
            self.name = name

        def read_browse_name(self):
            return types.SimpleNamespace(Name=self.name)

    class F:
        pos = 0
        kids = [M("Open"), M("Read"), M("Close")]

        def get_children(self):
            return self.kids

        def call_method(self, m, *args):
            calls.append(m.name)
            if m.name == "Open":
                return 7
            if m.name == "Read":
                n = getattr(args[1], "Value", args[1])
                chunk = data[self.pos:self.pos + n]
                self.pos += len(chunk)
                return chunk
            return None

    s = SiemensFiles({"host": "x"})
    s._node = lambda path: F()
    out = tmp_path / "w.mpf"
    assert s.fetch("Sinumerik/FileSystem/Work Pieces/WARMLOOP/WARMLOOP.MPF", str(out)) == len(data)
    assert out.read_bytes() == data and calls[0] == "Open" and calls[-1] == "Close"



def test_siemens_send_finds_the_new_file_by_name_when_createfile_gives_no_node_id(tmp_path):
    import sys
    import types
    test_siemens_fetch_uses_standard_open_read_close(tmp_path)          # installs the ua stand-in if needed
    from machine_monitor.transfer import SiemensFiles
    calls, written = [], []

    class M:
        def __init__(self, name):
            self.name = name

        def read_browse_name(self):
            return types.SimpleNamespace(Name=self.name)

    class FileNode(M):
        nodeid = "file-id"

        def get_children(self):
            return [M("Open"), M("Write"), M("Close")]

        def call_method(self, m, *args):
            calls.append(m.name)
            if m.name == "Open":
                return 9
            if m.name == "Write":
                written.append(getattr(args[1], "Value", args[1]))

    new = FileNode("TEST.MPF")

    class Dir(M):
        created = False

        def get_children(self):
            return [M("CreateFile"), M("Delete")] + ([new] if self.created else [])

        def call_method(self, m, *args):
            calls.append(m.name)
            if m.name == "CreateFile":
                self.created = True
                return [types.SimpleNamespace(Identifier="Sinumerik/FileSystem/Work Pieces/3D/TEST.mpf"), 4]

    src = tmp_path / "TEST.mpf"
    src.write_bytes(b"; TEST MONITOR\nM30\n")
    s = SiemensFiles({"host": "x"})
    s._node = lambda path: Dir("3D")
    s.send(str(src), "Sinumerik/FileSystem/Work Pieces/3D/", "TEST.mpf")           # lower case in, TEST.MPF out
    assert b"".join(written) == src.read_bytes()
    assert calls == ["CreateFile", "Write", "Close"]                 # the CreateFile handle is used


def test_memory_card_replace_keeps_a_backup_and_overwrites_without_delete(tmp_path):
    card, calls = {"O7777.NC": b"\nO7777 (OLD)\r\nM30\r\n%"}, []

    class CardFiles(FanucFiles):
        def open(self):
            self.drv = None

        def card_list(self):
            return [{"name": n, "dir": False, "size": len(d), "mtime": None, "comment": ""} for n, d in card.items()]

        def card_fetch(self, path, local, progress=None):
            calls.append("fetch")
            with open(local, "wb") as f:
                f.write(card[self._card_name(path)])
            return len(card[self._card_name(path)])

        def card_send(self, local, name, progress=None, overwrite=False):
            calls.append(("send", overwrite))
            if name in card and not overwrite:
                raise AssertionError("would be refused by the control")
            card[name] = open(local, "rb").read()

    svc, st = _svc(tmp_path, control="fanuc", transfer="send", memory_card="dnc", host="x")
    svc.session = lambda m: CardFiles(m)
    j = _wait(svc, svc.start_send("f1", "card:/", "O7777.NC", _upload(svc, b"O7777 (NEW)\nM30\n"))["id"])
    assert j["state"] == "exists"
    j = _wait(svc, svc.replace(j["id"])["id"])
    assert j["state"] == "done", j
    assert calls == ["fetch", ("send", True)] and b"NEW" in card["O7777.NC"]
    assert os.listdir(tmp_path / "transfer_backup" / "f1")


def test_fanuc_program_name_from_header(tmp_path):
    from machine_monitor.transfer import program_header_name, FanucFiles
    cases = {b"%\n<TEST>\nG0 X0\n%": "TEST", b"\r\n%\r\nO1234 (BRACKET)\r\nG0\r\n%": "O1234",
             b"G0 X0\nM30\n%": None, b"%\n<O7779.NC>\n%": "O7779.NC"}
    for data, want in cases.items():
        p = tmp_path / "0001.nc"
        p.write_bytes(data)
        assert program_header_name(str(p)) == want, data
    # sent under its own name, the header is kept as it is
    assert FanucFiles.prepare(b"%\n<TEST>\nG0 X0\n%", "TEST").split(b"\n")[1] == b"<TEST>"


def test_heidenhain_selected_program_may_be_replaced_in_manual_mode(tmp_path):
    svc, st = _svc(tmp_path)
    svc.machines["h1"] = {"id": "h1", "control": "heidenhain", "transfer": "send"}
    st.register_machine("h1", "H", "heidenhain")
    sel = {"program": "PART.H", "current_program": "PART.H", "online": True}
    st.update_live("h1", {**sel, "state": "IDLE", "mode": "AUTO"}, False)
    assert svc._in_use("h1", "TNC:/nc_prog/PART.H") == "selected"       # program run: not replaced
    st.update_live("h1", {**sel, "state": "SETUP", "mode": "MANUAL"}, False)
    assert svc._in_use("h1", "TNC:/nc_prog/PART.H") == ""               # manual mode: allowed, like TNCremo
    assert svc._use("h1", "PART.H") == ("selected", False)
    st.update_live("h1", {**sel, "state": "RUNNING", "mode": "AUTO"}, False)
    assert svc._in_use("h1", "PART.H") == "running"
    st.update_live("h1", {**sel, "state": "OFFLINE", "mode": "MANUAL", "online": False}, False)
    assert svc._in_use("h1", "PART.H") == "selected"                     # unknown now: stay safe
    st.update_live("f1", {"state": "IDLE", "mode": "MANUAL", "online": True, "program": "O1001",
                          "current_program": "O1001"}, False)
    assert svc._in_use("f1", "O1001") == "selected"                      # other controls: unchanged


def test_default_folder_opens_first(tmp_path):
    svc, st = _svc(tmp_path, transfer_folder="//CF_TEXT")
    st.update_live("f1", {"state": "RUNNING", "program_path": "//CNC_MEM/USER/PATH1/O1234"}, False)
    roots = svc.roots("f1")
    assert roots[0]["path"] == "//CF_TEXT/" and roots[0]["default"] and roots[0]["configured"]
    assert [r["path"] for r in roots].count("//CF_TEXT/") == 1
    assert not any(r.get("default") for r in roots[1:])          # the program folder is not opened first now
    svc2, st2 = _svc(tmp_path / "b", transfer_folder="//CNC_MEM/USER/PATH1/JOBS", _settings={})
    os.makedirs(tmp_path / "b" / "demo_files" / "f1" / "CNC_MEM" / "USER" / "PATH1" / "JOBS", exist_ok=True)
    r0 = svc2.roots("f1")[0]
    assert r0 == {**r0, "path": "//CNC_MEM/USER/PATH1/JOBS/", "label": "Default folder", "note": "JOBS", "default": True}


def test_heidenhain_default_folder_gets_backslash():
    assert TransferService._folder("heidenhain", "TNC:\\nc_prog\\BMO") == "TNC:\\nc_prog\\BMO\\"
    assert TransferService._folder("fanuc", "//CNC_MEM/USER/PATH1") == "//CNC_MEM/USER/PATH1/"
    assert TransferService._folder("fanuc", "") == ""


def test_server_folder_list_and_send(tmp_path, monkeypatch):
    src = tmp_path / "share" / "Programma's DVF5000-BMO"
    (src / "OLD").mkdir(parents=True)
    (src / "O5555.NC").write_bytes(b"%\nO5555\nM30\n%\n")
    (src / "~$lock.NC").write_bytes(b"x")
    (src / "OLD" / "O1.NC").write_bytes(b"%\nO1\nM30\n%\n")
    svc, st = _svc(tmp_path, transfer="send", program_source="N:\\Programma's DVF5000-BMO",
                   _settings={"drives": {"N:": str(tmp_path / "share")}})
    monkeypatch.setattr(os, "name", "posix")
    assert svc.local_path("N:\\Programma's DVF5000-BMO") == str(src)
    assert TransferService([], st, str(tmp_path / "x")).local_path("N:\\A\\b.nc") == "/mnt/n/A/b.nc"
    r = svc.source_list("f1")
    assert r["folder"] == "N:\\Programma's DVF5000-BMO" and [i["name"] for i in r["items"]] == ["OLD", "O5555.NC"]
    assert [i["name"] for i in svc.source_list("f1", "OLD")["items"]] == ["O1.NC"]
    for bad in ("..", "OLD/../..", "C:/x"):
        with pytest.raises(ValueError):
            svc.source_list("f1", bad)
    j = _wait(svc, svc.start_send_source("f1", "//CNC_MEM/USER/PATH1/", "O5555.NC")["id"])
    assert j["state"] == "done"
    assert "O5555.NC" in [e["name"] for e in svc.list("f1", "//CNC_MEM/USER/PATH1/")]   # simulator keeps the file name
    assert (src / "O5555.NC").exists()                               # the server's file is only read
    with pytest.raises(ValueError):
        svc.start_send_source("f1", "//CNC_MEM/USER/PATH1/", "OLD")   # a folder is not a file
    assert svc.info("f1")["source"] == "N:\\Programma's DVF5000-BMO"


def test_heidenhain_text_is_sent_with_nul_line_ends(tmp_path):
    from machine_monitor.transfer import HeidenhainFiles
    p = tmp_path / "55011-01A pos6 2e bewerking.h"
    p.write_bytes(b"0 BEGIN PGM X MM\r\n23 CYCL DEF 247 DATUM SETTING ~\r\n  Q339=4 ; DATUM NUMBER\r\n24 END PGM X MM\r\n")
    out = HeidenhainFiles.text_for_tnc(str(p))
    assert open(out, "rb").read() == (b"0 BEGIN PGM X MM\x0023 CYCL DEF 247 DATUM SETTING ~\x00"
                                      b"  Q339=4 ; DATUM NUMBER\x0024 END PGM X MM\x00")
    lf = tmp_path / "lf.h"
    lf.write_bytes(b"0 BEGIN PGM LF MM\n1 END PGM LF MM")       # LF only, no line end at the end
    assert open(HeidenhainFiles.text_for_tnc(str(lf)), "rb").read() == b"0 BEGIN PGM LF MM\x001 END PGM LF MM\x00"

    class Con:
        def __init__(self):
            self.sent = None
        def send_file(self, local_path, remote_path, override_file, binary_mode):
            self.sent = (open(local_path, "rb").read(), remote_path, binary_mode)
            return True
    h = HeidenhainFiles.__new__(HeidenhainFiles)
    h.con = Con()
    h.send(str(p), "TNC:\\PROGRAMMA", p.name)
    assert b"\r" not in h.con.sent[0] and b"\n" not in h.con.sent[0] and h.con.sent[0].count(b"\x00") == 4
    assert h.con.sent[1] == "TNC:\\PROGRAMMA\\" + p.name and not h.con.sent[2]
    assert not os.path.exists(str(p) + ".tnc")                        # converted copy removed


def test_heidenhain_text_blocks_end_at_a_line_end(tmp_path):
    """pyLSV2 reads (buffer size - 10) bytes per block; an iTNC 530 ends a line at every block end."""
    from machine_monitor.transfer import HeidenhainFiles, _WholeLinePath
    lines = [f"{i} L X+{i * 1.2345:.4f} Y-{i * 0.5:.4f} FMAX" for i in range(400)]
    p = tmp_path / "P.H"
    p.write_text("\n".join(lines) + "\n")
    src = HeidenhainFiles.text_for_tnc(str(p))
    path = _WholeLinePath(src)
    assert path.is_file() and path.name == "P.H.tnc"
    for size in (246, 1014, 4086):
        blocks = []
        with path.open("rb") as f:               # the same loop as pyLSV2's send_file
            while True:
                b = bytearray(f.read(size))
                if not b:
                    break
                assert len(b) <= size
                blocks.append(bytes(b))
        assert all(b.endswith(b"\x00") for b in blocks)
        assert b"".join(blocks) == open(src, "rb").read()
