use crate::updater;
use serde_json::Value;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

#[cfg(windows)]
use std::os::windows::io::AsRawHandle;
#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

#[cfg(windows)]
struct WinJobObject {
    handle: windows_sys::Win32::Foundation::HANDLE,
}

#[cfg(windows)]
unsafe impl Send for WinJobObject {}
#[cfg(windows)]
unsafe impl Sync for WinJobObject {}

#[cfg(windows)]
impl WinJobObject {
    fn new() -> Option<Self> {
        use std::mem::{size_of, zeroed};
        use std::ptr::null;
        use windows_sys::Win32::System::JobObjects::{
            CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };
        unsafe {
            let h = CreateJobObjectW(null(), null());
            if h.is_null() {
                return None;
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                h,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                windows_sys::Win32::Foundation::CloseHandle(h);
                return None;
            }
            Some(Self { handle: h })
        }
    }

    fn assign(&self, child: &Child) {
        use windows_sys::Win32::System::JobObjects::AssignProcessToJobObject;
        unsafe {
            let proc_handle = child.as_raw_handle() as windows_sys::Win32::Foundation::HANDLE;
            let _ = AssignProcessToJobObject(self.handle, proc_handle);
        }
    }
}

#[cfg(windows)]
impl Drop for WinJobObject {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                windows_sys::Win32::Foundation::CloseHandle(self.handle);
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct DesktopPaths {
    pub app_root: PathBuf,
    pub data_dir: PathBuf,
    pub python_exe: PathBuf,
    pub anchor_home: Option<PathBuf>,
}

impl DesktopPaths {
    pub fn discover() -> Self {
        let exe_dir = std::env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(Path::to_path_buf))
            .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

        let app_root = std::env::var("SOULFLOW_APP_ROOT")
            .ok()
            .map(|s| PathBuf::from(s.trim()))
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(exe_dir);

        let data_dir = std::env::var("SOULFLOW_DATA_DIR")
            .ok()
            .map(|s| PathBuf::from(s.trim()))
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| app_root.join("user_data"));

        let python_exe = Self::find_python(&app_root);

        let anchor_home = std::env::var("ANCHOR_HOME")
            .ok()
            .map(|s| PathBuf::from(s.trim()))
            .filter(|p| !p.as_os_str().is_empty())
            .or_else(|| {
                let candidate = data_dir.join("anchor");
                if candidate.is_dir() {
                    Some(candidate)
                } else {
                    None
                }
            });

        Self {
            app_root,
            data_dir,
            python_exe,
            anchor_home,
        }
    }

    fn find_python(app_root: &Path) -> PathBuf {
        let candidates = [
            app_root.join("runtime").join("python").join("python.exe"),
            app_root.join(".venv").join("Scripts").join("python.exe"),
            app_root
                .parent()
                .map(|p| p.join(".venv").join("Scripts").join("python.exe"))
                .unwrap_or_default(),
        ];
        for c in candidates {
            if !c.as_os_str().is_empty() && c.is_file() {
                return c;
            }
        }
        PathBuf::from("python.exe")
    }
}

pub fn append_desktop_log(data_dir: &Path, line: &str) {
    let log_dir = data_dir.join("logs");
    let _ = fs::create_dir_all(&log_dir);
    let log_path = log_dir.join("desktop.log");
    rotate_log_if_large(&log_path, 5 * 1024 * 1024);
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(log_path) {
        let _ = writeln!(f, "[{}] {}", updater::now_unix(), line);
    }
}

fn rotate_log_if_large(path: &Path, max_bytes: u64) {
    if let Ok(meta) = fs::metadata(path) {
        if meta.len() >= max_bytes {
            let backup = PathBuf::from(format!("{}.1", path.display()));
            let _ = fs::remove_file(&backup);
            let _ = fs::rename(path, &backup);
        }
    }
}

fn direct_agent(timeout_secs: u64) -> ureq::Agent {
    ureq::AgentBuilder::new()
        .try_proxy_from_env(false)
        .timeout_connect(Duration::from_secs(3))
        .timeout(Duration::from_secs(timeout_secs))
        .build()
}

pub fn pick_available_port(preferred: u16) -> u16 {
    for port in std::iter::once(preferred).chain(9301..=9399) {
        let addr = SocketAddr::from(([127, 0, 0, 1], port));
        // Actively probe first because Windows allows dual binds without SO_EXCLUSIVEADDRUSE
        if TcpStream::connect_timeout(&addr, Duration::from_millis(80)).is_ok() {
            continue;
        }
        if TcpListener::bind(addr).is_ok() {
            return port;
        }
    }
    TcpListener::bind(("127.0.0.1", 0))
        .ok()
        .and_then(|l| l.local_addr().ok())
        .map(|a| a.port())
        .unwrap_or(preferred)
}

pub struct SidecarInner {
    pub child: Option<Child>,
    pub port: u16,
    pub version: String,
    pub code_dir: PathBuf,
    pub ctl_url: String,
    pub ctl_token: String,
    #[cfg(windows)]
    job: Option<WinJobObject>,
}

#[derive(Clone)]
pub struct SidecarManager {
    pub paths: DesktopPaths,
    pub inner: Arc<Mutex<SidecarInner>>,
}

impl SidecarManager {
    pub fn new(paths: DesktopPaths, ctl_url: String, ctl_token: String) -> Self {
        let (ver, code_dir) = updater::resolve_active_slot(&paths.app_root);
        let preferred_port = std::env::var("SOULFLOW_PREFERRED_PORT")
            .ok()
            .and_then(|s| s.parse::<u16>().ok())
            .unwrap_or(9300);
        Self {
            paths,
            inner: Arc::new(Mutex::new(SidecarInner {
                child: None,
                port: preferred_port,
                version: ver,
                code_dir,
                ctl_url,
                ctl_token,
                #[cfg(windows)]
                job: WinJobObject::new(),
            })),
        }
    }

    pub fn current_url(&self) -> String {
        let g = self.inner.lock().unwrap();
        format!("http://127.0.0.1:{}/", g.port)
    }

    pub fn current_info(&self) -> (String, u16, PathBuf) {
        let g = self.inner.lock().unwrap();
        (g.version.clone(), g.port, g.code_dir.clone())
    }

    pub fn read_console_token(&self) -> Option<String> {
        let p = self.paths.data_dir.join("data").join(".console_token");
        fs::read_to_string(p)
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
    }

    pub fn start_slot(&self, version: &str, code_dir: &Path) -> Result<u16, String> {
        if !code_dir.join("app").join("desktop_entry.py").is_file() {
            return Err(format!(
                "代码槽位缺少 app/desktop_entry.py: {}",
                code_dir.display()
            ));
        }

        let _ = fs::create_dir_all(self.paths.data_dir.join("logs"));
        let log_file_path = self.paths.data_dir.join("logs").join("sidecar_stderr.log");
        rotate_log_if_large(&log_file_path, 5 * 1024 * 1024);
        let stderr_cfg = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_file_path)
            .map(Stdio::from)
            .unwrap_or_else(|_| Stdio::null());

        let (port, ctl_url, ctl_token) = {
            let mut g = self.inner.lock().unwrap();
            let chosen = pick_available_port(g.port);
            g.port = chosen;
            g.version = version.to_string();
            g.code_dir = code_dir.to_path_buf();
            (chosen, g.ctl_url.clone(), g.ctl_token.clone())
        };

        append_desktop_log(
            &self.paths.data_dir,
            &format!(
                "Launching sidecar v{} on 127.0.0.1:{} (python={}, code={})",
                version,
                port,
                self.paths.python_exe.display(),
                code_dir.display()
            ),
        );

        let mut cmd = Command::new(&self.paths.python_exe);
        cmd.arg("-m")
            .arg("app.desktop_entry")
            .arg("--host")
            .arg("127.0.0.1")
            .arg("--port")
            .arg(port.to_string())
            .arg("--code-dir")
            .arg(code_dir)
            .arg("--data-dir")
            .arg(&self.paths.data_dir)
            .arg("--app-root")
            .arg(&self.paths.app_root)
            .arg("--version")
            .arg(version)
            .env("PYTHONPATH", code_dir)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("PYTHONUTF8", "1")
            .env("SOULFLOW_DESKTOP", "1")
            .env("SOULFLOW_DESKTOP_CTL_URL", &ctl_url)
            .env("SOULFLOW_DESKTOP_CTL_TOKEN", &ctl_token)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(stderr_cfg);

        if let Some(ah) = &self.paths.anchor_home {
            cmd.arg("--anchor-home").arg(ah);
        }
        if std::env::var("SOULFLOW_DISABLE_ANCHOR_AUTOSTART").as_deref() == Ok("1") {
            cmd.arg("--no-anchor-autostart");
        }
        #[cfg(windows)]
        cmd.creation_flags(CREATE_NO_WINDOW);

        let child = cmd.spawn().map_err(|e| {
            format!(
                "无法启动 Python 后端 ({}): {e}",
                self.paths.python_exe.display()
            )
        })?;

        {
            let mut g = self.inner.lock().unwrap();
            #[cfg(windows)]
            if let Some(ref job) = g.job {
                job.assign(&child);
            }
            g.child = Some(child);
        }

        // Wait until /api/health returns 200 OK or process exits early
        let deadline = Instant::now() + Duration::from_secs(45);
        let health_url = format!("http://127.0.0.1:{port}/api/health");
        let agent = direct_agent(2);

        while Instant::now() < deadline {
            if let Ok(resp) = agent.get(&health_url).call() {
                if resp.status() == 200 {
                    let body_ok = resp
                        .into_string()
                        .ok()
                        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
                        .map(|v| {
                            let ok_flag = v.get("ok").and_then(|x| x.as_bool()) == Some(true);
                            let ver_ok = v
                                .get("version")
                                .and_then(|x| x.as_str())
                                .map(|s| s.trim().trim_start_matches('v') == version.trim().trim_start_matches('v'))
                                .unwrap_or(false);
                            ok_flag && ver_ok
                        })
                        .unwrap_or(false);
                    if body_ok {
                        append_desktop_log(
                            &self.paths.data_dir,
                            &format!("Sidecar v{version} healthy on http://127.0.0.1:{port}/"),
                        );
                        return Ok(port);
                    }
                }
            }
            {
                let mut g = self.inner.lock().unwrap();
                if let Some(ref mut ch) = g.child {
                    if let Ok(Some(status)) = ch.try_wait() {
                        g.child = None;
                        return Err(format!(
                            "后端进程提前退出（状态: {status}），请查看日志: {}",
                            log_file_path.display()
                        ));
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(160));
        }

        self.stop_graceful(false);
        Err(format!(
            "等待后端就绪超时（45 秒），请查看日志: {}",
            self.paths.data_dir.join("logs").join("sidecar.log").display()
        ))
    }

    pub fn boot_with_auto_rollback(&self) -> Result<(String, u16), String> {
        let (ver, code_dir) = updater::resolve_active_slot(&self.paths.app_root);
        match self.start_slot(&ver, &code_dir) {
            Ok(port) => Ok((ver, port)),
            Err(first_err) => {
                append_desktop_log(
                    &self.paths.data_dir,
                    &format!("Boot failed for v{ver}: {first_err}"),
                );
                if let Some(st) = updater::read_slot_state(&self.paths.app_root) {
                    if let Some(prev) = st.previous.filter(|p| !p.is_empty() && p != &ver) {
                        let prev_dir = updater::slot_dir(&self.paths.app_root, &prev);
                        if prev_dir.join("app").join("desktop_entry.py").is_file() {
                            append_desktop_log(
                                &self.paths.data_dir,
                                &format!("Auto-rolling back to previous slot v{prev}"),
                            );
                            let _ = updater::write_slot_state(
                                &self.paths.app_root,
                                &updater::SlotState {
                                    active: prev.clone(),
                                    previous: None,
                                    updated_at: updater::now_unix(),
                                    last_error: Some(format!("v{ver} 启动失败已自动回滚: {first_err}")),
                                },
                            );
                            if let Ok(port) = self.start_slot(&prev, &prev_dir) {
                                return Ok((prev, port));
                            }
                        }
                    }
                }
                Err(first_err)
            }
        }
    }

    pub fn stop_graceful(&self, stop_anchor: bool) {
        let (port, has_child) = {
            let g = self.inner.lock().unwrap();
            (g.port, g.child.is_some())
        };
        if !has_child {
            return;
        }
        append_desktop_log(
            &self.paths.data_dir,
            &format!("Stopping sidecar gracefully (port={port}, stop_anchor={stop_anchor})"),
        );
        if let Some(tok) = self.read_console_token() {
            let url = format!("http://127.0.0.1:{port}/api/desktop/shutdown");
            let origin = format!("http://127.0.0.1:{port}");
            let _ = direct_agent(4)
                .post(&url)
                .set("X-SF-Token", &tok)
                .set("Origin", &origin)
                .send_json(serde_json::json!({ "stop_anchor": stop_anchor }));
        }

        let deadline = Instant::now() + Duration::from_secs(18);
        while Instant::now() < deadline {
            let done = {
                let mut g = self.inner.lock().unwrap();
                match g.child.as_mut() {
                    None => true,
                    Some(ch) => match ch.try_wait() {
                        Ok(Some(_)) => {
                            g.child = None;
                            true
                        }
                        _ => false,
                    },
                }
            };
            if done {
                return;
            }
            std::thread::sleep(Duration::from_millis(120));
        }

        let mut g = self.inner.lock().unwrap();
        if let Some(mut ch) = g.child.take() {
            let _ = ch.kill();
            let _ = ch.wait();
        }
    }

    pub fn toggle_speaking(&self) -> Result<bool, String> {
        let port = self.inner.lock().unwrap().port;
        let tok = self
            .read_console_token()
            .ok_or_else(|| "找不到控制台令牌".to_string())?;
        let origin = format!("http://127.0.0.1:{port}");
        let agent = direct_agent(6);

        let state_resp: Value = agent
            .get(&format!("http://127.0.0.1:{port}/api/brain/state"))
            .set("X-SF-Token", &tok)
            .call()
            .map_err(|e| format!("读取主脑状态失败: {e}"))?
            .into_json()
            .map_err(|e| format!("解析主脑状态失败: {e}"))?;

        let paused = state_resp
            .pointer("/guard/paused_speaking")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let action = if paused {
            "resume_speaking"
        } else {
            "pause_speaking"
        };

        agent
            .post(&format!("http://127.0.0.1:{port}/api/brain/control"))
            .set("X-SF-Token", &tok)
            .set("Origin", &origin)
            .send_json(serde_json::json!({ "action": action }))
            .map_err(|e| format!("切换发言状态失败: {e}"))?;

        Ok(!paused)
    }
}
