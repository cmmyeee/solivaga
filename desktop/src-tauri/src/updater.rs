use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

#[cfg(windows)]
use std::os::windows::ffi::OsStrExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

const MAX_REMOTE_PACKAGE_BYTES: u64 = 100 * 1024 * 1024;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SlotState {
    pub active: String,
    #[serde(default)]
    pub previous: Option<String>,
    #[serde(default)]
    pub updated_at: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VersionMeta {
    pub version: String,
    #[serde(default = "default_min_runtime")]
    pub min_runtime: String,
    #[serde(default)]
    pub changelog: String,
    #[serde(default)]
    pub built_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RemoteManifest {
    pub version: String,
    #[serde(default = "default_min_runtime")]
    pub min_runtime: String,
    pub package_url: String,
    pub sha256: String,
    #[serde(default)]
    pub changelog: String,
}

fn default_min_runtime() -> String {
    "1.0.0".to_string()
}

pub fn now_unix() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn versions_dir(app_root: &Path) -> PathBuf {
    app_root.join("versions")
}

pub fn current_json_path(app_root: &Path) -> PathBuf {
    versions_dir(app_root).join("current.json")
}

pub fn slot_dir(app_root: &Path, version: &str) -> PathBuf {
    let clean = version.trim().trim_start_matches('v');
    versions_dir(app_root).join(format!("v{clean}"))
}

pub fn read_slot_state(app_root: &Path) -> Option<SlotState> {
    let p = current_json_path(app_root);
    let txt = fs::read_to_string(p).ok()?;
    serde_json::from_str::<SlotState>(&txt).ok()
}

#[cfg(windows)]
fn atomic_replace_file(src: &Path, dst: &Path) -> io::Result<()> {
    use windows_sys::Win32::Storage::FileSystem::{
        MoveFileExW, MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH,
    };
    let src_w: Vec<u16> = src.as_os_str().encode_wide().chain(std::iter::once(0)).collect();
    let dst_w: Vec<u16> = dst.as_os_str().encode_wide().chain(std::iter::once(0)).collect();
    let ok = unsafe {
        MoveFileExW(
            src_w.as_ptr(),
            dst_w.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    };
    if ok == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(not(windows))]
fn atomic_replace_file(src: &Path, dst: &Path) -> io::Result<()> {
    fs::rename(src, dst)
}

pub fn write_slot_state(app_root: &Path, state: &SlotState) -> Result<(), String> {
    let dir = versions_dir(app_root);
    fs::create_dir_all(&dir).map_err(|e| format!("创建 versions 目录失败: {e}"))?;
    let target = current_json_path(app_root);
    let tmp = dir.join(format!(".current.{}.tmp", now_unix()));
    let body = serde_json::to_string_pretty(state).map_err(|e| e.to_string())?;
    fs::write(&tmp, format!("{body}\n")).map_err(|e| format!("写入临时 current.json 失败: {e}"))?;
    if let Err(e) = atomic_replace_file(&tmp, &target) {
        let _ = fs::remove_file(&tmp);
        return Err(format!("原子替换 current.json 失败: {e}"));
    }
    Ok(())
}

pub fn resolve_active_slot(app_root: &Path) -> (String, PathBuf) {
    if let Some(st) = read_slot_state(app_root) {
        let dir = slot_dir(app_root, &st.active);
        if dir.join("app").join("desktop_entry.py").is_file() {
            return (st.active, dir);
        }
    }
    // Fallback: scan versions/v* if current.json is missing
    if let Ok(rd) = fs::read_dir(versions_dir(app_root)) {
        let mut cands: Vec<(String, PathBuf)> = rd
            .flatten()
            .filter_map(|e| {
                let p = e.path();
                let name = e.file_name().to_string_lossy().to_string();
                if p.is_dir() && name.starts_with('v') && p.join("app").join("desktop_entry.py").is_file() {
                    Some((name.trim_start_matches('v').to_string(), p))
                } else {
                    None
                }
            })
            .collect();
        cands.sort_by(|a, b| compare_semver(&b.0, &a.0));
        if let Some(best) = cands.into_iter().next() {
            return best;
        }
    }
    // Dev fallback: running directly inside repo tree
    for cand in [
        app_root.to_path_buf(),
        app_root.parent().map(Path::to_path_buf).unwrap_or_default(),
        app_root
            .parent()
            .and_then(Path::parent)
            .map(Path::to_path_buf)
            .unwrap_or_default(),
        app_root
            .parent()
            .and_then(Path::parent)
            .and_then(Path::parent)
            .map(Path::to_path_buf)
            .unwrap_or_default(),
    ] {
        if !cand.as_os_str().is_empty() && cand.join("app").join("desktop_entry.py").is_file() {
            return ("dev".to_string(), cand);
        }
    }
    ("1.0.0".to_string(), slot_dir(app_root, "1.0.0"))
}

pub fn read_runtime_version(app_root: &Path) -> String {
    let p = app_root.join("runtime").join("runtime_version.txt");
    fs::read_to_string(p)
        .ok()
        .map(|s| s.trim().trim_start_matches('v').to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "1.0.0".to_string())
}

fn parse_semver_parts(v: &str) -> ((u64, u64, u64), Option<String>) {
    let no_build = v.trim().trim_start_matches('v').split('+').next().unwrap_or("");
    let (core, pre) = match no_build.split_once('-') {
        Some((c, p)) => (c, Some(p.trim().to_ascii_lowercase())),
        None => (no_build, None),
    };
    let mut parts = core.split('.').map(|x| x.parse::<u64>().unwrap_or(0));
    (
        (
            parts.next().unwrap_or(0),
            parts.next().unwrap_or(0),
            parts.next().unwrap_or(0),
        ),
        pre.filter(|s| !s.is_empty()),
    )
}

pub fn version_is_safe(v: &str) -> bool {
    let s = v.trim().trim_start_matches('v');
    !s.is_empty()
        && s.len() <= 64
        && !s.contains("..")
        && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '+' | '_'))
}

pub fn compare_semver(a: &str, b: &str) -> std::cmp::Ordering {
    let (ac, ap) = parse_semver_parts(a);
    let (bc, bp) = parse_semver_parts(b);
    match ac.cmp(&bc) {
        std::cmp::Ordering::Equal => match (ap, bp) {
            (None, None) => std::cmp::Ordering::Equal,
            (Some(_), None) => std::cmp::Ordering::Less,
            (None, Some(_)) => std::cmp::Ordering::Greater,
            (Some(pa), Some(pb)) => pa.cmp(&pb),
        },
        other => other,
    }
}

pub fn sha256_file(path: &Path) -> Result<String, String> {
    let mut f = File::open(path).map_err(|e| format!("打开文件失败: {e}"))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = f.read(&mut buf).map_err(|e| format!("读取文件失败: {e}"))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(64);
    for b in digest {
        hex.push_str(&format!("{b:02x}"));
    }
    Ok(hex)
}

pub fn backup_sqlite_db(
    python_exe: &Path,
    code_dir: &Path,
    data_dir: &Path,
    tag: &str,
) -> Result<Option<PathBuf>, String> {
    let src = data_dir.join("data").join("brain.sqlite");
    if !src.is_file() {
        return Ok(None);
    }
    let backups = data_dir.join("backups");
    fs::create_dir_all(&backups).map_err(|e| format!("创建 backups 目录失败: {e}"))?;
    let clean_tag: String = tag
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '.' || c == '-' { c } else { '_' })
        .collect();
    let dst = backups.join(format!("brain_pre_{}_{}.sqlite", clean_tag, now_unix()));

    let mut cmd = Command::new(python_exe);
    cmd.arg("-m")
        .arg("app.desktop_entry")
        .arg("--backup-db")
        .arg(&src)
        .arg(&dst)
        .env("PYTHONPATH", code_dir)
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("PYTHONUTF8", "1");
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let out = cmd
        .output()
        .map_err(|e| format!("执行数据库在线备份失败: {e}"))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(format!("SQLite 备份返回非零退出码: {}", err.trim()));
    }

    // Rotate backups: keep latest 5 brain_pre_*.sqlite files
    if let Ok(rd) = fs::read_dir(&backups) {
        let mut files: Vec<(u64, PathBuf)> = rd
            .flatten()
            .filter_map(|e| {
                let p = e.path();
                let name = e.file_name().to_string_lossy().to_string();
                if p.is_file() && name.starts_with("brain_pre_") && name.ends_with(".sqlite") {
                    let mt = e
                        .metadata()
                        .ok()
                        .and_then(|m| m.modified().ok())
                        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                        .map(|d| d.as_secs())
                        .unwrap_or(0);
                    Some((mt, p))
                } else {
                    None
                }
            })
            .collect();
        files.sort_by(|a, b| b.0.cmp(&a.0));
        for (_, old_p) in files.into_iter().skip(5) {
            let _ = fs::remove_file(old_p);
        }
    }
    Ok(Some(dst))
}

fn strip_optional_single_root(rel: &Path, prefix: Option<&str>) -> Option<PathBuf> {
    if let Some(pref) = prefix {
        rel.strip_prefix(pref).ok().map(Path::to_path_buf)
    } else {
        Some(rel.to_path_buf())
    }
}

/// Validates and extracts the ZIP into an isolated staging directory (`versions/.staging_*`)
/// WITHOUT modifying the live active slot directory (safe while the sidecar is still running).
pub fn extract_and_stage_zip(
    app_root: &Path,
    zip_path: &Path,
    expected_sha256: Option<&str>,
) -> Result<(VersionMeta, PathBuf), String> {
    if !zip_path.is_file() {
        return Err(format!("找不到更新包: {}", zip_path.display()));
    }

    // Verify SHA-256 if caller supplied one OR an adjacent .sha256 file exists
    let wanted_sha = if let Some(s) = expected_sha256 {
        let t = s.trim().to_ascii_lowercase();
        if t.is_empty() { None } else { Some(t) }
    } else {
        let sidecar = PathBuf::from(format!("{}.sha256", zip_path.display()));
        if sidecar.is_file() {
            fs::read_to_string(&sidecar)
                .ok()
                .and_then(|s| s.split_whitespace().next().map(|x| x.to_ascii_lowercase()))
                .filter(|s| s.len() == 64 && s.chars().all(|c| c.is_ascii_hexdigit()))
        } else {
            None
        }
    };
    if let Some(want) = wanted_sha {
        let actual = sha256_file(zip_path)?;
        if actual != want {
            return Err(format!(
                "更新包 SHA-256 校验失败（期望 {}，实际 {}）",
                &want[..12.min(want.len())],
                &actual[..12.min(actual.len())]
            ));
        }
    }

    let file = File::open(zip_path).map_err(|e| format!("无法打开更新包: {e}"))?;
    let mut archive = zip::ZipArchive::new(file).map_err(|e| format!("更新包不是有效的 ZIP 文件: {e}"))?;

    // Detect if all entries sit under a single wrapper directory (e.g. soulflow-v1.0.1/...)
    let mut has_root_version_json = false;
    let mut single_prefix: Option<String> = None;
    let mut multiple_roots = false;
    for i in 0..archive.len() {
        let entry = archive.by_index(i).map_err(|e| format!("读取 ZIP 条目失败: {e}"))?;
        let Some(rel) = entry.enclosed_name() else {
            return Err("更新包包含非法路径（拒绝解压）".to_string());
        };
        if rel == Path::new("version.json") {
            has_root_version_json = true;
        }
        if let Some(first) = rel.components().next() {
            let fstr = first.as_os_str().to_string_lossy().to_string();
            match &single_prefix {
                None => single_prefix = Some(fstr),
                Some(prev) if prev != &fstr => multiple_roots = true,
                _ => {}
            }
        }
    }
    let strip_prefix = if !has_root_version_json && !multiple_roots {
        single_prefix
    } else {
        None
    };

    // Read & validate version.json first
    let mut meta: Option<VersionMeta> = None;
    let mut has_entry = false;
    let mut has_web = false;
    for i in 0..archive.len() {
        let entry = archive.by_index(i).map_err(|e| format!("读取 ZIP 失败: {e}"))?;
        let Some(raw_rel) = entry.enclosed_name() else {
            continue;
        };
        let Some(rel) = strip_optional_single_root(&raw_rel, strip_prefix.as_deref()) else {
            continue;
        };
        if rel == Path::new("version.json") {
            let mut s = String::new();
            entry
                .take(MAX_VERSION_JSON_BYTES + 1)
                .read_to_string(&mut s)
                .map_err(|e| format!("读取 version.json 失败: {e}"))?;
            if s.len() as u64 > MAX_VERSION_JSON_BYTES {
                return Err("version.json 体积超过 1 MB 上限，拒绝解压".to_string());
            }
            meta = Some(
                serde_json::from_str::<VersionMeta>(&s)
                    .map_err(|e| format!("version.json 格式错误: {e}"))?,
            );
        } else if rel == Path::new("app/desktop_entry.py") {
            has_entry = true;
        } else if rel == Path::new("web/index.html") {
            has_web = true;
        }
    }

    let meta = meta.ok_or_else(|| "更新包缺少 version.json，不是合法的 SoulFlow 热更新包".to_string())?;
    let clean_ver = meta.version.trim().trim_start_matches('v').to_string();
    if clean_ver.is_empty()
        || !clean_ver
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-' || c == '_')
    {
        return Err(format!("非法版本号: {}", meta.version));
    }
    if !has_entry || !has_web {
        return Err("更新包内容不完整（必须包含 app/desktop_entry.py 与 web/index.html）".to_string());
    }

    let cur_rt = read_runtime_version(app_root);
    if compare_semver(&meta.min_runtime, &cur_rt) == std::cmp::Ordering::Greater {
        return Err(format!(
            "此更新包需要底座运行环境 >= v{}（当前底座 v{}），请下载完整安装包升级",
            meta.min_runtime, cur_rt
        ));
    }

    let vdir = versions_dir(app_root);
    fs::create_dir_all(&vdir).map_err(|e| format!("创建 versions 目录失败: {e}"))?;
    let staging = vdir.join(format!(".staging_v{}_{}_{}", clean_ver, now_unix(), uuid::Uuid::new_v4().simple()));
    if staging.exists() {
        let _ = fs::remove_dir_all(&staging);
    }
    fs::create_dir_all(&staging).map_err(|e| format!("创建临时解压目录失败: {e}"))?;

    let extract_res: Result<(), String> = (|| {
        let mut total_bytes: u64 = 0;
        for i in 0..archive.len() {
            let entry = archive.by_index(i).map_err(|e| format!("解压条目失败: {e}"))?;
            let Some(raw_rel) = entry.enclosed_name() else {
                continue;
            };
            let Some(rel) = strip_optional_single_root(&raw_rel, strip_prefix.as_deref()) else {
                continue;
            };
            if rel.as_os_str().is_empty() {
                continue;
            }
            let out_path = staging.join(&rel);
            if entry.is_dir() {
                fs::create_dir_all(&out_path).map_err(|e| format!("创建目录失败: {e}"))?;
            } else {
                if let Some(parent) = out_path.parent() {
                    fs::create_dir_all(parent).map_err(|e| format!("创建父目录失败: {e}"))?;
                }
                let mut out_file = File::create(&out_path).map_err(|e| format!("写入文件失败: {e}"))?;
                let copied = io::copy(&mut entry.take(MAX_EXTRACT_ENTRY_BYTES + 1), &mut out_file)
                    .map_err(|e| format!("拷贝文件失败: {e}"))?;
                if copied > MAX_EXTRACT_ENTRY_BYTES {
                    return Err(format!("更新包单文件超过 {} MB 上限，拒绝解压", MAX_EXTRACT_ENTRY_BYTES / (1024 * 1024)));
                }
                total_bytes = total_bytes.saturating_add(copied);
                if total_bytes > MAX_EXTRACT_TOTAL_BYTES {
                    return Err(format!("更新包解压总体积超过 {} MB 上限，拒绝解压", MAX_EXTRACT_TOTAL_BYTES / (1024 * 1024)));
                }
            }
        }
        Ok(())
    })();

    if let Err(e) = extract_res {
        let _ = fs::remove_dir_all(&staging);
        return Err(e);
    }

    let mut clean_meta = meta;
    clean_meta.version = clean_ver;
    Ok((clean_meta, staging))
}

/// Moves a previously staged directory into `versions/v{version}` AFTER the old sidecar has stopped.
/// Returns `(final_dir, optional_replaced_backup_dir)` so caller can restore on failed health check.
pub fn commit_staged_dir(
    app_root: &Path,
    version: &str,
    staging_dir: &Path,
) -> Result<(PathBuf, Option<PathBuf>), String> {
    let vdir = versions_dir(app_root);
    let final_dir = slot_dir(app_root, version);
    let mut replaced_backup: Option<PathBuf> = None;

    if final_dir.exists() {
        let replaced = vdir.join(format!(".replaced_v{}_{}_{}", version, now_unix(), uuid::Uuid::new_v4().simple()));
        rename_with_retry(&final_dir, &replaced).map_err(|e| {
            let _ = fs::remove_dir_all(staging_dir);
            format!("备份旧同版本槽位失败（可能被杀软或进程占用）: {e}")
        })?;
        if let Err(e) = rename_with_retry(staging_dir, &final_dir) {
            let rb_err = rename_with_retry(&replaced, &final_dir).err();
            if rb_err.is_none() {
                let _ = fs::remove_dir_all(staging_dir);
            }
            return Err(match rb_err {
                None => format!("切换到新版本目录失败: {e}"),
                Some(re) => format!("切换到新版本目录失败 ({e})，且恢复旧槽位失败 ({re})，备份保留在 {}", replaced.display()),
            });
        }
        replaced_backup = Some(replaced);
    } else {
        rename_with_retry(staging_dir, &final_dir).map_err(|e| {
            let _ = fs::remove_dir_all(staging_dir);
            format!("落盘新版本目录失败（可能被杀软或进程占用）: {e}")
        })?;
    }
    Ok((final_dir, replaced_backup))
}

pub fn restore_replaced_dir(final_dir: &Path, replaced_backup: Option<PathBuf>) {
    if let Some(backup) = replaced_backup {
        if backup.is_dir() {
            let failed_dir = final_dir.with_file_name(format!(
                ".failed_{}_{}",
                now_unix(),
                uuid::Uuid::new_v4().simple()
            ));
            let moved_aside = if final_dir.exists() {
                rename_with_retry(final_dir, &failed_dir).is_ok()
            } else {
                true
            };
            if moved_aside && rename_with_retry(&backup, final_dir).is_ok() && failed_dir.exists() {
                let _ = fs::remove_dir_all(&failed_dir);
            }
        }
    }
}

fn resolve_manifest_package_url(manifest_url: &str, raw_pkg_url: &str) -> Result<String, String> {
    let pkg = raw_pkg_url.trim();
    if pkg.is_empty() {
        return Err("manifest.json 缺少 package_url".to_string());
    }
    let low = pkg.to_ascii_lowercase();
    if low.starts_with("https://") || low.starts_with("http://") {
        return Ok(pkg.to_string());
    }
    if pkg.contains("://") || pkg.starts_with("//") || pkg.contains("..") || pkg.contains('\\') {
        return Err(format!("非法的 package_url: {pkg}"));
    }
    let base = match manifest_url.rfind('/') {
        Some(idx) => &manifest_url[..=idx],
        None => return Err("无法解析相对 package_url 基准路径".to_string()),
    };
    Ok(format!("{base}{}", pkg.trim_start_matches('/')))
}

const USER_AGENT: &str = concat!("Solivaga-Desktop/", env!("CARGO_PKG_VERSION"));
const MAX_MANIFEST_BYTES: u64 = 1024 * 1024;
const MAX_VERSION_JSON_BYTES: u64 = 1024 * 1024;
const MAX_EXTRACT_ENTRY_BYTES: u64 = 64 * 1024 * 1024;
const MAX_EXTRACT_TOTAL_BYTES: u64 = 512 * 1024 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
enum ProxyDecision {
    Proxy(String),
    Direct,
    Unset,
    Unsupported(String),
}

fn is_github_host(host: &str) -> bool {
    let h = host.to_ascii_lowercase();
    h == "github.com"
        || h.ends_with(".github.com")
        || h == "githubusercontent.com"
        || h.ends_with(".githubusercontent.com")
}

fn allow_http_update_url(url: &str) -> bool {
    let Some((scheme, host)) = extract_scheme_and_host(url) else {
        return false;
    };
    if scheme == "https" {
        return true;
    }
    if scheme == "http" {
        return host_is_loopback(&host)
            || std::env::var("SOULFLOW_ALLOW_HTTP_UPDATE").as_deref() == Ok("1");
    }
    false
}

fn rename_with_retry(src: &Path, dst: &Path) -> io::Result<()> {
    let mut last_err: Option<io::Error> = None;
    for attempt in 0..7u32 {
        match fs::rename(src, dst) {
            Ok(()) => return Ok(()),
            Err(e) => {
                let retryable = e.kind() == io::ErrorKind::PermissionDenied
                    || matches!(e.raw_os_error(), Some(5) | Some(32) | Some(33));
                last_err = Some(e);
                if !retryable || attempt == 6 {
                    break;
                }
                std::thread::sleep(Duration::from_millis(150 + u64::from(attempt) * 80));
            }
        }
    }
    Err(last_err.unwrap_or_else(|| io::Error::new(io::ErrorKind::Other, "rename failed")))
}

fn extract_scheme_and_host(url: &str) -> Option<(String, String)> {
    let trimmed = url.trim();
    let (scheme_raw, rest) = trimmed.split_once("://")?;
    let scheme = scheme_raw.to_ascii_lowercase();
    let authority = rest.split(['/', '?', '#']).next()?;
    let host_port = authority.rsplit('@').next()?;
    let host = if let Some(ipv6) = host_port.strip_prefix('[') {
        ipv6.split(']').next()?
    } else {
        host_port.split(':').next()?
    };
    let clean = host.trim().to_ascii_lowercase();
    if clean.is_empty() {
        None
    } else {
        Some((scheme, clean))
    }
}

fn host_is_loopback(host: &str) -> bool {
    let h = host.trim().trim_start_matches('[').trim_end_matches(']').to_ascii_lowercase();
    if h == "localhost" {
        return true;
    }
    h.parse::<std::net::IpAddr>()
        .map(|ip| ip.is_loopback())
        .unwrap_or(false)
}

fn wildcard_match(pattern: &str, text: &str) -> bool {
    let p = pattern.as_bytes();
    let t = text.as_bytes();
    let (mut pi, mut ti) = (0usize, 0usize);
    let mut star_pi: Option<usize> = None;
    let mut star_ti = 0usize;
    while ti < t.len() {
        if pi < p.len() && p[pi] == t[ti] {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == b'*' {
            star_pi = Some(pi);
            pi += 1;
            star_ti = ti;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            star_ti += 1;
            ti = star_ti;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == b'*' {
        pi += 1;
    }
    pi == p.len()
}

fn strip_rule_port(rule: &str) -> &str {
    if rule.starts_with('[') {
        return rule.split(']').next().unwrap_or(rule).trim_start_matches('[');
    }
    if rule.matches(':').count() == 1 {
        return rule.split(':').next().unwrap_or(rule);
    }
    rule
}

fn host_matches_bypass(host: &str, rules: &str) -> bool {
    let h = host.trim().trim_start_matches('[').trim_end_matches(']').to_ascii_lowercase();
    if host_is_loopback(&h) {
        return true;
    }
    for raw in rules.split([',', ';']) {
        let rule = raw.trim().to_ascii_lowercase();
        if rule.is_empty() {
            continue;
        }
        if rule == "*" {
            return true;
        }
        if rule == "<local>" {
            if !h.contains('.') && !h.contains(':') {
                return true;
            }
            continue;
        }
        let pat = strip_rule_port(&rule);
        if pat.contains('*') {
            if wildcard_match(pat, &h) {
                return true;
            }
            continue;
        }
        let stripped = pat.strip_prefix('.').unwrap_or(pat);
        if h == stripped || h.ends_with(&format!(".{stripped}")) {
            return true;
        }
    }
    false
}

fn normalize_http_proxy_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.is_empty() {
        return Err("empty".to_string());
    }
    let (scheme, rest) = if let Some((s, r)) = trimmed.split_once("://") {
        (s.to_ascii_lowercase(), r.trim())
    } else {
        ("http".to_string(), trimmed)
    };
    if scheme != "http" {
        return Err(format!("仅支持 HTTP 代理，暂不支持 {scheme} 代理 ({})", sanitize_proxy_label(trimmed)));
    }
    if rest.is_empty() {
        return Err("代理地址缺少主机名".to_string());
    }
    let host_part = rest.rsplit('@').next().unwrap_or(rest);
    if host_part.starts_with('[') {
        return Err("当前内置更新器暂不支持 IPv6 字面量代理地址".to_string());
    }
    Ok(format!("http://{rest}"))
}

fn parse_proxy_server_for_scheme_detailed(raw: &str, scheme: &str) -> ProxyDecision {
    let s = raw.trim();
    if s.is_empty() {
        return ProxyDecision::Unset;
    }
    if !s.contains('=') {
        return match normalize_http_proxy_url(s) {
            Ok(p) => ProxyDecision::Proxy(p),
            Err(reason) => ProxyDecision::Unsupported(reason),
        };
    }
    let mut https_val: Option<&str> = None;
    let mut http_val: Option<&str> = None;
    let mut socks_val: Option<&str> = None;
    for part in s.split(';') {
        if let Some((k, v)) = part.split_once('=') {
            let kl = k.trim().to_ascii_lowercase();
            let vt = v.trim();
            if vt.is_empty() {
                continue;
            }
            match kl.as_str() {
                "https" => https_val = Some(vt),
                "http" => http_val = Some(vt),
                "socks" | "socks4" | "socks5" => socks_val = Some(vt),
                _ => {}
            }
        }
    }
    let candidates: Vec<&str> = if scheme == "https" {
        [https_val, http_val].into_iter().flatten().collect()
    } else {
        [http_val].into_iter().flatten().collect()
    };
    let mut first_err: Option<String> = None;
    for cand in candidates {
        match normalize_http_proxy_url(cand) {
            Ok(p) => return ProxyDecision::Proxy(p),
            Err(reason) => {
                if first_err.is_none() {
                    first_err = Some(reason);
                }
            }
        }
    }
    if let Some(err) = first_err {
        return ProxyDecision::Unsupported(err);
    }
    if let Some(sv) = socks_val {
        return ProxyDecision::Unsupported(format!(
            "检测到仅配置了 SOCKS 代理 ({})，当前内置更新器仅支持 HTTP 代理",
            sanitize_proxy_label(sv)
        ));
    }
    ProxyDecision::Unset
}

fn sanitize_proxy_label(proxy_url: &str) -> String {
    let without_scheme = proxy_url
        .split_once("://")
        .map(|(_, rest)| rest)
        .unwrap_or(proxy_url);
    without_scheme
        .rsplit('@')
        .next()
        .unwrap_or(without_scheme)
        .trim_end_matches('/')
        .to_string()
}

fn env_var_nonempty(keys: &[&str]) -> Option<String> {
    for k in keys {
        if let Ok(v) = std::env::var(k) {
            let t = v.trim();
            if !t.is_empty() {
                return Some(t.to_string());
            }
        }
    }
    None
}

fn resolve_proxy_from_env(scheme: &str, host: &str) -> ProxyDecision {
    if host_is_loopback(host) {
        return ProxyDecision::Direct;
    }
    if let Some(no_proxy) = env_var_nonempty(&["NO_PROXY", "no_proxy"]) {
        if host_matches_bypass(host, &no_proxy) {
            return ProxyDecision::Direct;
        }
    }
    let keys: &[&str] = if scheme == "https" {
        &["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"]
    } else {
        &["HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"]
    };
    let mut unsupported: Option<String> = None;
    for k in keys {
        if let Ok(v) = std::env::var(k) {
            if v.trim().is_empty() {
                continue;
            }
            match parse_proxy_server_for_scheme_detailed(&v, scheme) {
                ProxyDecision::Proxy(p) => return ProxyDecision::Proxy(p),
                ProxyDecision::Unsupported(reason) => {
                    if unsupported.is_none() {
                        unsupported = Some(reason);
                    }
                }
                _ => {}
            }
        }
    }
    match unsupported {
        Some(r) => ProxyDecision::Unsupported(r),
        None => ProxyDecision::Unset,
    }
}

#[cfg(windows)]
fn read_reg_dword(hkey: windows_sys::Win32::System::Registry::HKEY, name: &str) -> Option<u32> {
    use windows_sys::Win32::System::Registry::{RegQueryValueExW, REG_DWORD};
    let name_w: Vec<u16> = name.encode_utf16().chain(std::iter::once(0)).collect();
    let mut val_type: u32 = 0;
    let mut data: u32 = 0;
    let mut data_len: u32 = std::mem::size_of::<u32>() as u32;
    let rc = unsafe {
        RegQueryValueExW(
            hkey,
            name_w.as_ptr(),
            std::ptr::null(),
            &mut val_type,
            &mut data as *mut u32 as *mut u8,
            &mut data_len,
        )
    };
    if rc == 0 && val_type == REG_DWORD && data_len == 4 {
        Some(data)
    } else {
        None
    }
}

#[cfg(windows)]
fn read_reg_string(hkey: windows_sys::Win32::System::Registry::HKEY, name: &str) -> Option<String> {
    use windows_sys::Win32::System::Registry::{RegQueryValueExW, REG_EXPAND_SZ, REG_SZ};
    let name_w: Vec<u16> = name.encode_utf16().chain(std::iter::once(0)).collect();
    let mut val_type: u32 = 0;
    let mut data_len: u32 = 0;
    let rc = unsafe {
        RegQueryValueExW(
            hkey,
            name_w.as_ptr(),
            std::ptr::null(),
            &mut val_type,
            std::ptr::null_mut(),
            &mut data_len,
        )
    };
    if rc != 0 || (val_type != REG_SZ && val_type != REG_EXPAND_SZ) || data_len == 0 || data_len > 16384 {
        return None;
    }
    let mut buf = vec![0u8; data_len as usize];
    let rc = unsafe {
        RegQueryValueExW(
            hkey,
            name_w.as_ptr(),
            std::ptr::null(),
            &mut val_type,
            buf.as_mut_ptr(),
            &mut data_len,
        )
    };
    if rc != 0 {
        return None;
    }
    let u16_slice: Vec<u16> = buf[..(data_len as usize)]
        .chunks_exact(2)
        .map(|c| u16::from_le_bytes([c[0], c[1]]))
        .collect();
    let end = u16_slice.iter().position(|&c| c == 0).unwrap_or(u16_slice.len());
    let s = String::from_utf16_lossy(&u16_slice[..end]).trim().to_string();
    if s.is_empty() { None } else { Some(s) }
}

#[cfg(windows)]
fn resolve_proxy_from_wininet(scheme: &str, host: &str) -> ProxyDecision {
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegOpenKeyExW, HKEY, HKEY_CURRENT_USER, KEY_READ,
    };
    if host_is_loopback(host) {
        return ProxyDecision::Direct;
    }
    let subkey_w: Vec<u16> = "Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings"
        .encode_utf16()
        .chain(std::iter::once(0))
        .collect();
    let mut hkey: HKEY = std::ptr::null_mut();
    let rc = unsafe { RegOpenKeyExW(HKEY_CURRENT_USER, subkey_w.as_ptr(), 0, KEY_READ, &mut hkey) };
    if rc != 0 || hkey.is_null() {
        return ProxyDecision::Unset;
    }
    let result = (|| {
        let enabled = read_reg_dword(hkey, "ProxyEnable").unwrap_or(0);
        if enabled == 0 {
            if let Some(pac) = read_reg_string(hkey, "AutoConfigURL") {
                return ProxyDecision::Unsupported(format!(
                    "检测到系统 PAC 自动代理脚本 ({})，内置更新器暂不执行 PAC 脚本",
                    sanitize_proxy_label(&pac)
                ));
            }
            return ProxyDecision::Unset;
        }
        if let Some(override_rules) = read_reg_string(hkey, "ProxyOverride") {
            if host_matches_bypass(host, &override_rules) {
                return ProxyDecision::Direct;
            }
        }
        match read_reg_string(hkey, "ProxyServer") {
            Some(server) => parse_proxy_server_for_scheme_detailed(&server, scheme),
            None => ProxyDecision::Unset,
        }
    })();
    unsafe {
        let _ = RegCloseKey(hkey);
    }
    result
}

#[cfg(not(windows))]
fn resolve_proxy_from_wininet(_scheme: &str, _host: &str) -> ProxyDecision {
    ProxyDecision::Unset
}

fn resolve_proxy_decision(url: &str) -> (ProxyDecision, bool) {
    let Some((scheme, host)) = extract_scheme_and_host(url) else {
        return (ProxyDecision::Unset, false);
    };
    match resolve_proxy_from_env(&scheme, &host) {
        ProxyDecision::Proxy(p) => (ProxyDecision::Proxy(p), false),
        ProxyDecision::Direct => (ProxyDecision::Direct, false),
        ProxyDecision::Unsupported(env_warn) => match resolve_proxy_from_wininet(&scheme, &host) {
            ProxyDecision::Proxy(p) => (ProxyDecision::Proxy(p), true),
            ProxyDecision::Direct => (ProxyDecision::Direct, true),
            _ => (ProxyDecision::Unsupported(env_warn), false),
        },
        ProxyDecision::Unset => (resolve_proxy_from_wininet(&scheme, &host), true),
    }
}

pub fn describe_proxy_for_url(url: &str) -> String {
    match resolve_proxy_decision(url).0 {
        ProxyDecision::Proxy(p) => sanitize_proxy_label(&p),
        ProxyDecision::Direct => "direct".to_string(),
        ProxyDecision::Unset => "direct".to_string(),
        ProxyDecision::Unsupported(w) => format!("direct ({w})"),
    }
}

fn build_https_agent(
    proxy_url: Option<&str>,
    https_only: bool,
    connect_secs: u64,
    total_secs: u64,
) -> Result<(ureq::Agent, Option<String>), String> {
    let connector = native_tls::TlsConnector::new()
        .map_err(|e| format!("初始化系统 TLS 失败: {e}"))?;
    let mut builder = ureq::AgentBuilder::new()
        .tls_connector(std::sync::Arc::new(connector))
        .https_only(https_only)
        .user_agent(USER_AGENT)
        .timeout_connect(Duration::from_secs(connect_secs))
        .timeout(Duration::from_secs(total_secs));
    let mut proxy_label = None;
    if let Some(pu) = proxy_url {
        match ureq::Proxy::new(pu) {
            Ok(proxy) => {
                proxy_label = Some(sanitize_proxy_label(pu));
                builder = builder.proxy(proxy);
            }
            Err(e) => {
                return Err(format!("代理配置无效 ({}): {e}", sanitize_proxy_label(pu)));
            }
        }
    }
    Ok((builder.build(), proxy_label))
}

fn format_net_err(
    action: &str,
    target_url: &str,
    proxy_label: Option<&str>,
    unsupported_note: Option<&str>,
    err: ureq::Error,
) -> String {
    let is_gh = extract_scheme_and_host(target_url)
        .map(|(_, h)| is_github_host(&h))
        .unwrap_or(false);
    let source = if is_gh { "从 GitHub " } else { "从远程地址 " };
    let route = match (proxy_label, unsupported_note) {
        (Some(p), _) => format!("代理 {p}"),
        (None, Some(note)) => format!("直连；{note}"),
        (None, None) => "直连".to_string(),
    };
    let hint = if is_gh {
        "（国内网络访问 GitHub 可能需要开启 HTTP 系统代理，如 Clash/v2rayN；或直接下载更新包后点「从更新包热更新 (.zip)」手动更新）"
    } else {
        "（请检查网络/系统代理设置，或改用「从更新包热更新 (.zip)」手动更新）"
    };
    format!("{source}{action}失败（{route}）: {err} {hint}")
}

fn ureq_get_with_proxy_fallback(
    url: &str,
    connect_secs: u64,
    total_secs: u64,
    action_label: &str,
) -> Result<ureq::Response, String> {
    let https_only = extract_scheme_and_host(url)
        .map(|(s, _)| s == "https")
        .unwrap_or(true);
    let (decision, from_wininet) = resolve_proxy_decision(url);
    let (proxy_opt, unsupported_note) = match decision {
        ProxyDecision::Proxy(p) => (Some(p), None),
        ProxyDecision::Unsupported(note) => (None, Some(note)),
        ProxyDecision::Direct | ProxyDecision::Unset => (None, None),
    };
    let (agent, proxy_label) = build_https_agent(proxy_opt.as_deref(), https_only, connect_secs, total_secs)?;
    match agent.get(url).call() {
        Ok(resp) => Ok(resp),
        Err(first_err) => {
            let can_retry_direct = from_wininet
                && proxy_opt.is_some()
                && matches!(
                    first_err.kind(),
                    ureq::ErrorKind::ConnectionFailed | ureq::ErrorKind::Dns
                );
            if can_retry_direct {
                let (direct_agent, _) = build_https_agent(None, https_only, connect_secs, total_secs)?;
                if let Ok(resp) = direct_agent.get(url).call() {
                    return Ok(resp);
                }
            }
            Err(format_net_err(
                action_label,
                url,
                proxy_label.as_deref(),
                unsupported_note.as_deref(),
                first_err,
            ))
        }
    }
}

pub fn fetch_remote_manifest(url: &str) -> Result<RemoteManifest, String> {
    let trimmed = url.trim();
    if !allow_http_update_url(trimmed) {
        return Err("更新清单地址必须使用 https://（仅本机回环调试允许 http://）".to_string());
    }
    let resp = ureq_get_with_proxy_fallback(trimmed, 8, 20, "拉取更新清单")?;
    let mut body = Vec::new();
    resp.into_reader()
        .take(MAX_MANIFEST_BYTES + 1)
        .read_to_end(&mut body)
        .map_err(|e| format!("读取 manifest.json 失败: {e}"))?;
    if body.len() as u64 > MAX_MANIFEST_BYTES {
        return Err("manifest.json 体积超过 1 MB 上限，已拒绝解析".to_string());
    }
    let mut manifest = serde_json::from_slice::<RemoteManifest>(&body)
        .map_err(|e| format!("解析 manifest.json 失败: {e}"))?;

    let sha = manifest.sha256.trim().to_ascii_lowercase();
    if sha.len() != 64 || !sha.chars().all(|c| c.is_ascii_hexdigit()) {
        return Err("manifest.json 的 sha256 字段无效（必须为 64 位十六进制）".to_string());
    }
    manifest.sha256 = sha;
    manifest.package_url = resolve_manifest_package_url(trimmed, &manifest.package_url)?;
    if !allow_http_update_url(&manifest.package_url) {
        return Err("更新包下载地址必须使用 https://（拒绝明文 HTTP 降级）".to_string());
    }
    Ok(manifest)
}

pub fn download_remote_package(url: &str, dest: &Path) -> Result<(), String> {
    let trimmed = url.trim();
    if !allow_http_update_url(trimmed) {
        return Err("更新包下载地址必须使用 https://（仅本机回环调试允许 http://）".to_string());
    }
    let resp = ureq_get_with_proxy_fallback(trimmed, 10, 120, "下载更新包")?;
    if let Some(p) = dest.parent() {
        fs::create_dir_all(p).map_err(|e| format!("创建临时下载目录失败: {e}"))?;
    }
    let mut limited = resp.into_reader().take(MAX_REMOTE_PACKAGE_BYTES + 1);
    let mut out = File::create(dest).map_err(|e| format!("创建下载文件失败: {e}"))?;
    let written = io::copy(&mut limited, &mut out).map_err(|e| {
        let _ = fs::remove_file(dest);
        format!("保存下载文件失败: {e}")
    })?;
    if written > MAX_REMOTE_PACKAGE_BYTES {
        drop(out);
        let _ = fs::remove_file(dest);
        return Err("远程更新包体积超过 100 MB 上限，已拒绝下载".to_string());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extract_scheme_and_host_cases() {
        assert_eq!(
            extract_scheme_and_host("https://github.com/cmmyeee/solivaga/releases/latest/download/manifest.json"),
            Some(("https".into(), "github.com".into()))
        );
        assert_eq!(
            extract_scheme_and_host("http://127.0.0.1:9300/manifest.json"),
            Some(("http".into(), "127.0.0.1".into()))
        );
        assert_eq!(
            extract_scheme_and_host("http://[::1]:8080/a"),
            Some(("http".into(), "::1".into()))
        );
        assert_eq!(
            extract_scheme_and_host("https://user:pass@Example.COM:443/x"),
            Some(("https".into(), "example.com".into()))
        );
    }

    #[test]
    fn parse_wininet_per_protocol_proxy() {
        assert_eq!(
            parse_proxy_server_for_scheme_detailed("127.0.0.1:7688", "https"),
            ProxyDecision::Proxy("http://127.0.0.1:7688".into())
        );
        assert_eq!(
            parse_proxy_server_for_scheme_detailed("http=127.0.0.1:7890;https=127.0.0.1:7891;socks=127.0.0.1:7892", "https"),
            ProxyDecision::Proxy("http://127.0.0.1:7891".into())
        );
        assert_eq!(
            parse_proxy_server_for_scheme_detailed("http=127.0.0.1:7890;https=https://127.0.0.1:7891", "https"),
            ProxyDecision::Proxy("http://127.0.0.1:7890".into())
        );
        assert!(matches!(
            parse_proxy_server_for_scheme_detailed("socks=127.0.0.1:7892", "https"),
            ProxyDecision::Unsupported(_)
        ));
        assert!(matches!(
            parse_proxy_server_for_scheme_detailed("socks5://127.0.0.1:7892", "https"),
            ProxyDecision::Unsupported(_)
        ));
        assert!(matches!(
            parse_proxy_server_for_scheme_detailed("http://[::1]:7890", "https"),
            ProxyDecision::Unsupported(_)
        ));
        assert_eq!(
            parse_proxy_server_for_scheme_detailed("http://127.0.0.1:7688/", "https"),
            ProxyDecision::Proxy("http://127.0.0.1:7688".into())
        );
    }

    #[test]
    fn bypass_loopback_and_wildcard_rules() {
        assert!(host_matches_bypass("127.0.0.1", ""));
        assert!(host_matches_bypass("localhost", ""));
        assert!(host_matches_bypass("::1", ""));
        assert!(!host_matches_bypass("127.example.com", ""));
        assert!(host_matches_bypass("intranet", "<local>"));
        assert!(host_matches_bypass("192.168.1.5", "192.168.*;<local>"));
        assert!(host_matches_bypass("api.deepseek.com", "deepseek.com,.deepseek.com"));
        assert!(host_matches_bypass("foo.local", "*.local"));
        assert!(host_matches_bypass("internal.corp", "internal.corp:8080"));
        assert!(!host_matches_bypass("github.com", "localhost;127.*;192.168.*;<local>;*.local"));
    }

    #[test]
    fn https_and_semver_guards() {
        assert!(allow_http_update_url("https://github.com/cmmyeee/solivaga/releases/latest/download/manifest.json"));
        assert!(!allow_http_update_url("http://example.com/manifest.json"));
        assert!(allow_http_update_url("http://127.0.0.1:9300/manifest.json"));
        assert_eq!(compare_semver("1.2.24-beta.1", "1.2.24"), std::cmp::Ordering::Less);
        assert_eq!(compare_semver("1.2.24+build.5", "1.2.24"), std::cmp::Ordering::Equal);
        assert_eq!(compare_semver("1.2.23", "1.2.22"), std::cmp::Ordering::Greater);
    }

    #[test]
    fn sanitize_proxy_label_strips_credentials() {
        assert_eq!(sanitize_proxy_label("http://user:secret@127.0.0.1:7688/"), "127.0.0.1:7688");
        assert_eq!(sanitize_proxy_label("http://127.0.0.1:7688"), "127.0.0.1:7688");
    }

    #[test]
    #[ignore]
    fn live_fetch_manifest_via_system_proxy() {
        let url = "https://github.com/cmmyeee/solivaga/releases/latest/download/manifest.json";
        let proxy = describe_proxy_for_url(url);
        assert!(!proxy.starts_with("direct"), "expected system/env proxy to be detected, got: {proxy}");
        let manifest = fetch_remote_manifest(url).expect("live manifest fetch should succeed");
        assert!(!manifest.version.is_empty());
        assert_eq!(manifest.sha256.len(), 64);
    }
}
