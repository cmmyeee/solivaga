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

fn parse_semver(v: &str) -> (u64, u64, u64) {
    let clean = v.trim().trim_start_matches('v').split('-').next().unwrap_or("");
    let mut parts = clean.split('.').map(|x| x.parse::<u64>().unwrap_or(0));
    (
        parts.next().unwrap_or(0),
        parts.next().unwrap_or(0),
        parts.next().unwrap_or(0),
    )
}

pub fn compare_semver(a: &str, b: &str) -> std::cmp::Ordering {
    parse_semver(a).cmp(&parse_semver(b))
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
        .env("PYTHONDONTWRITEBYTECODE", "1");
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
        let mut entry = archive.by_index(i).map_err(|e| format!("读取 ZIP 失败: {e}"))?;
        let Some(raw_rel) = entry.enclosed_name() else {
            continue;
        };
        let Some(rel) = strip_optional_single_root(&raw_rel, strip_prefix.as_deref()) else {
            continue;
        };
        if rel == Path::new("version.json") {
            let mut s = String::new();
            entry
                .read_to_string(&mut s)
                .map_err(|e| format!("读取 version.json 失败: {e}"))?;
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
    let staging = vdir.join(format!(".staging_v{}_{}", clean_ver, now_unix()));
    if staging.exists() {
        let _ = fs::remove_dir_all(&staging);
    }
    fs::create_dir_all(&staging).map_err(|e| format!("创建临时解压目录失败: {e}"))?;

    let extract_res: Result<(), String> = (|| {
        for i in 0..archive.len() {
            let mut entry = archive.by_index(i).map_err(|e| format!("解压条目失败: {e}"))?;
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
                io::copy(&mut entry, &mut out_file).map_err(|e| format!("拷贝文件失败: {e}"))?;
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
        let replaced = vdir.join(format!(".replaced_v{}_{}", version, now_unix()));
        fs::rename(&final_dir, &replaced).map_err(|e| {
            let _ = fs::remove_dir_all(staging_dir);
            format!("备份旧同版本槽位失败: {e}")
        })?;
        if let Err(e) = fs::rename(staging_dir, &final_dir) {
            let _ = fs::rename(&replaced, &final_dir);
            let _ = fs::remove_dir_all(staging_dir);
            return Err(format!("切换到新版本目录失败: {e}"));
        }
        replaced_backup = Some(replaced);
    } else {
        fs::rename(staging_dir, &final_dir).map_err(|e| {
            let _ = fs::remove_dir_all(staging_dir);
            format!("落盘新版本目录失败: {e}")
        })?;
    }
    Ok((final_dir, replaced_backup))
}

pub fn restore_replaced_dir(final_dir: &Path, replaced_backup: Option<PathBuf>) {
    if let Some(backup) = replaced_backup {
        if backup.is_dir() {
            let _ = fs::remove_dir_all(final_dir);
            let _ = fs::rename(&backup, final_dir);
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

pub fn fetch_remote_manifest(url: &str) -> Result<RemoteManifest, String> {
    let low = url.trim().to_ascii_lowercase();
    if !low.starts_with("https://") && !low.starts_with("http://") {
        return Err("更新清单 URL 必须以 https:// 或 http:// 开头".to_string());
    }
    let agent = ureq::AgentBuilder::new()
        .timeout_connect(Duration::from_secs(12))
        .timeout(Duration::from_secs(30))
        .build();
    let resp = agent
        .get(url)
        .call()
        .map_err(|e| format!("拉取远程更新清单失败: {e}"))?;
    let mut manifest = resp
        .into_json::<RemoteManifest>()
        .map_err(|e| format!("解析 manifest.json 失败: {e}"))?;

    let sha = manifest.sha256.trim().to_ascii_lowercase();
    if sha.len() != 64 || !sha.chars().all(|c| c.is_ascii_hexdigit()) {
        return Err("manifest.json 的 sha256 字段无效（必须为 64 位十六进制）".to_string());
    }
    manifest.sha256 = sha;
    manifest.package_url = resolve_manifest_package_url(url, &manifest.package_url)?;
    Ok(manifest)
}

pub fn download_remote_package(url: &str, dest: &Path) -> Result<(), String> {
    let low = url.trim().to_ascii_lowercase();
    if !low.starts_with("https://") && !low.starts_with("http://") {
        return Err("更新包下载地址必须以 https:// 或 http:// 开头".to_string());
    }
    let agent = ureq::AgentBuilder::new()
        .timeout_connect(Duration::from_secs(15))
        .timeout(Duration::from_secs(180))
        .build();
    let resp = agent
        .get(url)
        .call()
        .map_err(|e| format!("下载更新包失败: {e}"))?;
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
