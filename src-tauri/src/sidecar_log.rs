use std::{
    fs::{File, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    path::PathBuf,
    sync::{mpsc, Arc, Mutex},
    thread,
};

use serde::Deserialize;

pub(crate) const SIDECAR_LOG_MAX_BYTES: u64 = 8 * 1024 * 1024;

#[derive(Debug, Clone, Deserialize)]
pub(crate) struct ListeningEvent {
    pub(crate) event: String,
    pub(crate) port: u16,
    pub(crate) version: String,
    #[serde(default)]
    pub(crate) token: Option<String>,
    #[serde(default)]
    pub(crate) pipe_name: Option<String>,
}

#[derive(Debug)]
pub(crate) struct BoundedSidecarLog {
    path: PathBuf,
    file: File,
    bytes_written: u64,
    max_bytes: u64,
}

impl BoundedSidecarLog {
    pub(crate) fn open(path: PathBuf, max_bytes: u64) -> std::io::Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let file = OpenOptions::new().create(true).append(true).open(&path)?;
        let bytes_written = file.metadata().map(|metadata| metadata.len()).unwrap_or(0);
        Ok(Self {
            path,
            file,
            bytes_written,
            max_bytes,
        })
    }

    pub(crate) fn write_line(&mut self, source: &str, line: &str) -> std::io::Result<()> {
        let prefix = format!("[{source}] ");
        let suffix = "…[truncated]\n";
        let record = if prefix.len() + line.len() + 1 > self.max_bytes as usize {
            let available = (self.max_bytes as usize).saturating_sub(prefix.len() + suffix.len());
            let mut end = available.min(line.len());
            while end > 0 && !line.is_char_boundary(end) {
                end -= 1;
            }
            format!("{prefix}{}{suffix}", &line[..end])
        } else {
            format!("{prefix}{line}\n")
        };
        if self.bytes_written + record.len() as u64 > self.max_bytes {
            self.rotate()?;
        }
        self.file.write_all(record.as_bytes())?;
        self.file.flush()?;
        self.bytes_written += record.len() as u64;
        Ok(())
    }

    fn rotate(&mut self) -> std::io::Result<()> {
        self.file.flush()?;
        let rotated = self.path.with_extension("log.1");
        let _ = std::fs::remove_file(&rotated);
        let _ = std::fs::rename(&self.path, &rotated);
        self.file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&self.path)?;
        self.bytes_written = 0;
        Ok(())
    }
}

pub(crate) fn spawn_output_drain<R>(
    reader: R,
    source: &'static str,
    log: Arc<Mutex<BoundedSidecarLog>>,
    sensitive_token: String,
    ready_sender: Option<mpsc::SyncSender<Result<ListeningEvent, String>>>,
) where
    R: Read + Send + 'static,
{
    thread::spawn(move || {
        drain_output(
            reader,
            source,
            &log,
            &sensitive_token,
            ready_sender.as_ref(),
        );
    });
}

pub(crate) fn drain_output<R: Read>(
    reader: R,
    source: &str,
    log: &Arc<Mutex<BoundedSidecarLog>>,
    sensitive_token: &str,
    ready_sender: Option<&mpsc::SyncSender<Result<ListeningEvent, String>>>,
) {
    let mut ready_reported = false;
    let mut extra_token: Option<String> = None;
    for result in BufReader::new(reader).lines() {
        let line = match result {
            Ok(line) => line,
            Err(error) => {
                if let Ok(mut writer) = log.lock() {
                    let _ = writer.write_line(source, &format!("stream read failed: {error}"));
                }
                break;
            }
        };
        if !ready_reported {
            if let Ok(event) = serde_json::from_str::<ListeningEvent>(line.trim()) {
                if event.event == "listening" {
                    if let Some(ref runtime_tok) = event.token {
                        if !runtime_tok.is_empty() && runtime_tok != sensitive_token {
                            extra_token = Some(runtime_tok.clone());
                        }
                    }
                    if let Some(sender) = ready_sender {
                        let _ = sender.send(Ok(event));
                    }
                    ready_reported = true;
                    if let Ok(mut writer) = log.lock() {
                        let _ = writer.write_line(source, "listening event received");
                    }
                    continue;
                }
            }
        }
        let mut safe_line = if sensitive_token.is_empty() {
            line
        } else {
            line.replace(sensitive_token, "[REDACTED]")
        };
        if let Some(ref extra) = extra_token {
            safe_line = safe_line.replace(extra, "[REDACTED]");
        }
        if let Ok(mut writer) = log.lock() {
            let _ = writer.write_line(source, &safe_line);
        }
    }
    if !ready_reported {
        if let Some(sender) = ready_sender {
            let _ = sender.send(Err(
                "sidecar output ended before a listening event".to_string()
            ));
        }
    }
}
