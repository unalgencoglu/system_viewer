"""
Toplayıcı doğrulama testi: bizim /proc'tan okuduğumuz değerleri psutil ile karşılaştırır.

psutil uygulamanın kendisinde (Linux'ta) KULLANILMAZ; burada sadece
"bizim ölçümlerimiz doğru mu?" sorusuna cevap vermek için bağımsız bir
referans olarak kullanılıyor. Çıktı rapora konabilir.

Çalıştırma (proje klasöründe):
    pip install psutil
    python3 validate_psutil.py          # normal kullanıcı
    sudo venv/bin/python validate_psutil.py   # tüm süreçlerin fd'leri dahil

Yapılan kontroller:
    1. Fonksiyonlar base.py'deki şemaya uygun değer döndürüyor mu
    2. Genel bellek ve CPU yüzdesi
    3. Tüm süreç tablosu: isim, durum, kullanıcı, RSS, thread, açık dosya sayısı
    4. Süreç CPU yüzdesi (CPU yakan bir alt süreçle)
    5. Süreç detayı: exe, cmdline, PPID, nice, VMS, başlama zamanı, açık dosyalar
    6. Süreç kontrolü: duraklat / devam / nice / sonlandır, zombi durumu

Not: Windows'ta da çalışır ama orada toplayıcı zaten psutil kullandığı için
asıl anlamlı sonuç Linux'ta alınır.
"""
import os
import platform
import subprocess
import sys
import tempfile
import time

try:
    import psutil
except ImportError:
    sys.exit("psutil kurulu değil: pip install psutil")

import collector

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

IS_LINUX = platform.system() == "Linux"
CORES = psutil.cpu_count()

# /proc/<pid>/stat durum harfi -> psutil durum adı
PSUTIL_STATE = {
    "R": "running", "S": "sleeping", "D": "disk-sleep", "Z": "zombie",
    "T": "stopped", "t": "tracing-stop", "I": "idle", "X": "dead",
    "P": "parked", "W": "waking", "K": "wake-kill",
}

results = []   # (bölüm, kontrol, başarılı mı, ayrıntı)
section = ""


def header(title):
    global section
    section = title
    print(f"\n=== {title} ===")


def check(name, ok, detail=""):
    results.append((section, name, ok, detail))
    mark = "[ OK ]" if ok else "[HATA]"
    print(f"{mark} {name}" + (f"  ->  {detail}" if detail else ""))
    return ok


def close(a, b, tol):
    return abs(a - b) <= tol


def mb(n):
    return f"{n / 1024 ** 2:.1f} MB"


# --------------------------------------------------------------------------
# 1. Şema
# --------------------------------------------------------------------------

def test_schema():
    header("1. Dönüş şeması (base.py)")

    info = collector.get_system_info()
    check("get_system_info alanları", isinstance(info.get("os"), str) and isinstance(info.get("uptime"), str),
          f"os={info.get('os')!r}, uptime={info.get('uptime')!r}")

    stats = collector.get_system_stats()
    cpu, ram = stats.get("cpu", {}), stats.get("ram", {})
    ok = (isinstance(cpu.get("percent"), float) and isinstance(cpu.get("cores"), int)
          and len(cpu.get("per_core", [])) == cpu.get("cores")
          and all(k in ram for k in ("percent", "used_gb", "total_gb")))
    check("get_system_stats alanları", ok, f"{cpu.get('cores')} çekirdek, model={cpu.get('model')!r}")

    procs = collector.get_processes()
    keys = {"pid", "name", "state", "user", "cpu", "mem", "rss", "threads", "open_files"}
    missing = [p["pid"] for p in procs if not keys <= p.keys()]
    check("get_processes alanları", procs and not missing,
          f"{len(procs)} süreç" + (f", eksik alanlı: {missing[:5]}" if missing else ""))

    bad_cpu = [p for p in procs if not 0 <= p["cpu"] <= 100]
    check("süreç CPU% 0-100 aralığında", not bad_cpu, ", ".join(f"{p['pid']}={p['cpu']}" for p in bad_cpu[:5]))

    detail = collector.get_process_detail(os.getpid())
    keys_d = keys | {"ppid", "exe", "cmdline", "nice", "vms", "start_time", "files"}
    check("get_process_detail alanları", detail is not None and keys_d <= detail.keys(),
          "" if detail else "None döndü")

    check("olmayan PID için None", collector.get_process_detail(999_999_9) is None)


# --------------------------------------------------------------------------
# 2. Genel bellek ve CPU
# --------------------------------------------------------------------------

def test_system():
    header("2. Genel bellek ve CPU")

    vm = psutil.virtual_memory()
    ram = collector.get_system_stats()["ram"]
    total_gb = round(vm.total / 1024 ** 3, 2)
    check("toplam RAM", ram["total_gb"] == total_gb, f"biz {ram['total_gb']} GB, psutil {total_gb} GB")
    check("RAM kullanımı % (±1)", close(ram["percent"], vm.percent, 1.0),
          f"biz %{ram['percent']}, psutil %{vm.percent}")

    # Aynı aralıkta iki ölçüm: önce ikisini de "sıfırla", 2 sn bekle, sonra oku.
    collector.get_system_stats()
    psutil.cpu_percent(None)
    psutil.cpu_percent(None, percpu=True)
    time.sleep(2)
    ours = collector.get_system_stats()["cpu"]
    ref = psutil.cpu_percent(None)
    ref_cores = psutil.cpu_percent(None, percpu=True)

    check("çekirdek sayısı", ours["cores"] == CORES, f"biz {ours['cores']}, psutil {CORES}")
    check("toplam CPU % (±5)", close(ours["percent"], ref, 5.0), f"biz %{ours['percent']}, psutil %{ref}")
    worst = max((abs(a - b) for a, b in zip(ours["per_core"], ref_cores)), default=0)
    check("çekirdek başına CPU % (±10)", worst <= 10, f"en büyük fark {worst:.1f} puan")


# --------------------------------------------------------------------------
# 3. Süreç tablosu
# --------------------------------------------------------------------------

def name_matches(ours, ref):
    # Çekirdek süreç adını 15 karakterde keser (TASK_COMM_LEN = 16).
    # psutil kesilmiş adları cmdline'dan tamamlar, biz /proc/<pid>/stat'taki
    # kesik adı gösteriyoruz.
    return ours == ref or (len(ours) == 15 and ref.startswith(ours))


def test_process_table():
    header("3. Süreç tablosu (tüm süreçler)")

    ours = {p["pid"]: p for p in collector.get_processes()}
    attrs = ["name", "status", "username", "memory_info", "num_threads"]
    if IS_LINUX:
        attrs.append("num_fds")
    ref = {p.pid: p.info for p in psutil.process_iter(attrs)}

    common = sorted(ours.keys() & ref.keys())
    only_ours = ours.keys() - ref.keys()
    only_ref = ref.keys() - ours.keys()
    check("süreç listesi aynı", len(only_ours) + len(only_ref) <= 3,
          f"ortak {len(common)}, sadece bizde {len(only_ours)}, sadece psutil'de {len(only_ref)} "
          "(ölçüm arasında açılıp kapanan süreçler fark yaratabilir)")

    fields = {
        "isim": lambda o, r: r["name"] is None or name_matches(o["name"], r["name"]),
        # Windows'ta "ALAN\kullanıcı" biçiminde olabilir, sadece kullanıcı adına bakıyoruz.
        "kullanıcı": lambda o, r: r["username"] is None or o["user"] == "?"
                                  or o["user"].split("\\")[-1] == r["username"].split("\\")[-1],
        "RSS (±%5 veya ±256 KB)": lambda o, r: r["memory_info"] is None or close(
            o["rss"], r["memory_info"].rss, max(256 * 1024, r["memory_info"].rss * 0.05)),
        "thread sayısı (±1)": lambda o, r: r["num_threads"] is None or close(o["threads"], r["num_threads"], 1),
    }
    if IS_LINUX:
        fields["durum harfi"] = lambda o, r: r["status"] is None or PSUTIL_STATE.get(o["state"]) == r["status"]
        # Erişim yoksa ikisi de None olmalı; varsa sayı birkaç fd oynayabilir.
        fields["açık dosya sayısı (±2)"] = lambda o, r: (
            (o["open_files"] is None) == (r["num_fds"] is None)
            and (o["open_files"] is None or close(o["open_files"], r["num_fds"], 2)))

    for label, same in fields.items():
        bad = [pid for pid in common if not same(ours[pid], ref[pid])]
        rate = 100 * (len(common) - len(bad)) / len(common) if common else 0
        detail = f"{len(common) - len(bad)}/{len(common)} eşleşti (%{rate:.1f})"
        if bad:
            examples = []
            for pid in bad[:3]:
                o, r = ours[pid], ref[pid]
                mi = r["memory_info"]
                examples.append(
                    f"pid {pid} {o['name']}: biz(state={o['state']}, user={o['user']}, rss={o['rss']}, "
                    f"thr={o['threads']}, fd={o['open_files']}) psutil(status={r['status']}, "
                    f"user={r['username']}, rss={mi.rss if mi else None}, thr={r['num_threads']}, "
                    f"fd={r.get('num_fds')})")
            detail += "\n         " + "\n         ".join(examples)
        # Ölçümler birkaç ms arayla alındığı için %95 eşleşme yeterli sayılıyor.
        check(label, rate >= 95, detail)


# --------------------------------------------------------------------------
# 4. Süreç CPU yüzdesi
# --------------------------------------------------------------------------

def test_process_cpu():
    header("4. Süreç CPU yüzdesi (CPU yakan alt süreç)")

    burner = subprocess.Popen([sys.executable, "-c", "while True: pass"])
    try:
        time.sleep(0.5)
        ref_proc = psutil.Process(burner.pid)
        collector.get_processes()
        ref_proc.cpu_percent(None)
        time.sleep(2)
        ours = next((p["cpu"] for p in collector.get_processes() if p["pid"] == burner.pid), None)
        ref = ref_proc.cpu_percent(None)
    finally:
        burner.kill()
        burner.wait()

    if not check("alt süreç tabloda bulundu", ours is not None):
        return
    # Biz tüm sisteme göre (0-100), psutil tek çekirdeğe göre (top gibi, 0-100×çekirdek) veriyor.
    ours_per_core = ours * CORES
    check("tek çekirdeği tam kullanıyor (~100%)", ours_per_core >= 80,
          f"biz %{ours} sistem = %{ours_per_core:.1f} tek çekirdek")
    check("psutil ile aynı (±10 puan, çekirdek başına)", close(ours_per_core, ref, 10),
          f"biz %{ours_per_core:.1f}, psutil %{ref:.1f}")


# --------------------------------------------------------------------------
# 5. Süreç detayı
# --------------------------------------------------------------------------

def test_detail():
    header("5. Süreç detayı (bu script'in kendi süreci)")

    tmp = tempfile.NamedTemporaryFile(prefix="validate_", suffix=".txt", delete=False)
    tmp.write(b"test")
    tmp.flush()
    try:
        me = psutil.Process()
        d = collector.get_process_detail(os.getpid())

        check("exe", os.path.realpath(d["exe"] or "") == os.path.realpath(me.exe()), f"{d['exe']}")
        check("cmdline", d["cmdline"] == " ".join(me.cmdline()), d["cmdline"])
        check("PPID", d["ppid"] == me.ppid(), f"biz {d['ppid']}, psutil {me.ppid()}")
        if IS_LINUX:
            check("nice", d["nice"] == me.nice(), f"biz {d['nice']}, psutil {me.nice()}")
        mi = me.memory_info()
        check("VMS (sanal bellek, ±1 MB)", close(d["vms"], mi.vms, 1024 ** 2), f"biz {mb(d['vms'])}, psutil {mb(mi.vms)}")
        check("RSS (fiziksel bellek, ±1 MB)", close(d["rss"], mi.rss, 1024 ** 2), f"biz {mb(d['rss'])}, psutil {mb(mi.rss)}")
        check("başlama zamanı (±1 sn)", close(d["start_time"], me.create_time(), 1.0),
              f"biz {d['start_time']:.2f}, psutil {me.create_time():.2f}")

        paths = {f["path"] for f in d["files"] or []}
        real_tmp = os.path.realpath(tmp.name)
        check("açtığımız geçici dosya listede", any(os.path.realpath(p) == real_tmp for p in paths if os.path.isabs(p)), tmp.name)
        ref_paths = {os.path.realpath(f.path) for f in me.open_files()}
        missing = ref_paths - {os.path.realpath(p) for p in paths if os.path.isabs(p)}
        check("psutil'in gördüğü tüm dosyalar bizde de var", not missing, ", ".join(sorted(missing)[:3]))
        if IS_LINUX:
            types = sorted({f["type"] for f in d["files"]})
            check("fd 0, 1, 2 (stdin/out/err) mevcut", {0, 1, 2} <= {f["fd"] for f in d["files"]},
                  f"{len(d['files'])} fd, türler: {', '.join(types)}")
    finally:
        tmp.close()
        os.unlink(tmp.name)


# --------------------------------------------------------------------------
# 6. Süreç kontrolü
# --------------------------------------------------------------------------

def state_of(pid):
    d = collector.get_process_detail(pid)
    return d["state"] if d else None


def wait_state(pid, wanted, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        s = state_of(pid)
        if s in wanted:
            return s
        time.sleep(0.05)
    return state_of(pid)


def test_control():
    header("6. Süreç kontrolü (sinyaller, nice, zombi)")

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    ref = psutil.Process(child.pid)
    try:
        time.sleep(0.3)
        if IS_LINUX:
            check("başlangıç durumu S (uyuyor)", wait_state(child.pid, {"S"}) == "S", f"durum {state_of(child.pid)}")

        ok, msg = collector.control_process(child.pid, "suspend")
        check("duraklat (SIGSTOP)", ok, msg)
        if IS_LINUX:
            s = wait_state(child.pid, {"T"})
            check("durum T oldu", s == "T" and ref.status() == "stopped", f"biz {s}, psutil {ref.status()}")

        ok, msg = collector.control_process(child.pid, "resume")
        check("devam ettir (SIGCONT)", ok, msg)
        if IS_LINUX:
            s = wait_state(child.pid, {"S", "R"})
            check("durum tekrar S veya R oldu", s in ("S", "R"), f"biz {s}, psutil {ref.status()}")

        ok, msg = collector.control_process(child.pid, "nice", 10)
        check("nice 10 yap", ok, msg)
        if IS_LINUX:
            d = collector.get_process_detail(child.pid)
            check("nice değeri okundu", d["nice"] == 10 == ref.nice(), f"biz {d['nice']}, psutil {ref.nice()}")
            ok, msg = collector.control_process(child.pid, "nice", -5)
            if os.geteuid() == 0:
                check("nice -5 (root)", ok, msg)
            else:
                check("nice -5 root olmadan reddedildi", not ok, msg)

        ok, msg = collector.control_process(child.pid, "terminate")
        check("sonlandır (SIGTERM)", ok, msg)
        try:
            code = child.wait(timeout=3)
            check("süreç kapandı", True, f"çıkış kodu {code}")
        except subprocess.TimeoutExpired:
            check("süreç kapandı", False, "3 sn içinde kapanmadı")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()

    check("kapanan süreç için None", collector.get_process_detail(child.pid) is None)
    ok, msg = collector.control_process(child.pid, "kill")
    check("kapanan sürece sinyal hata verdi", not ok, msg)
    check("PID 1 korunuyor", not collector.control_process(1, "kill")[0])

    if IS_LINUX:
        # Hemen çıkan ama ebeveyni (biz) wait() çağırmayan süreç zombi kalır.
        zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        s = wait_state(zombie.pid, {"Z"}, timeout=3)
        check("zombi süreç Z olarak görünüyor", s == "Z", f"biz {s}, psutil {psutil.Process(zombie.pid).status()}")
        zombie.wait()   # çıkış kodunu alınca çekirdek PCB'yi siler
        check("wait() sonrası zombi kayboldu", state_of(zombie.pid) is None)


# --------------------------------------------------------------------------

def main():
    print(f"Sistem: {platform.system()} {platform.release()}, Python {platform.python_version()}, "
          f"psutil {psutil.__version__}, kullanıcı {'root' if IS_LINUX and os.geteuid() == 0 else 'normal'}")
    if not IS_LINUX:
        print("Uyarı: Windows'ta toplayıcı zaten psutil kullanıyor; asıl karşılaştırma Linux'ta anlamlı.")

    for test in (test_schema, test_system, test_process_table, test_process_cpu, test_detail, test_control):
        try:
            test()
        except Exception as e:   # bir bölüm çökerse diğerleri yine çalışsın
            check(f"{test.__name__} çöktü", False, f"{type(e).__name__}: {e}")

    failed = [r for r in results if not r[2]]
    print(f"\nSONUÇ: {len(results) - len(failed)}/{len(results)} kontrol geçti.")
    for sec, name, _, detail in failed:
        print(f"  - [{sec}] {name}: {detail.splitlines()[0] if detail else ''}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
