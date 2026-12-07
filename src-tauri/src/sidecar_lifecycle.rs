use std::{
    path::PathBuf,
    process::Child,
    sync::{Condvar, Mutex},
};

type StopChild = fn(&mut Child, Option<&PathBuf>);

#[derive(Debug, Default)]
struct SidecarSlot {
    child: Option<Child>,
    lock_path: Option<PathBuf>,
    stopping: bool,
}

struct StoppingResetGuard<'a> {
    slot: &'a Mutex<SidecarSlot>,
    cv: &'a Condvar,
}

impl Drop for StoppingResetGuard<'_> {
    fn drop(&mut self) {
        if let Ok(mut slot) = self.slot.lock() {
            slot.stopping = false;
            self.cv.notify_all();
        }
    }
}

/// Owns the desktop application's single Sidecar generation.
///
/// Tauri exits through `std::process::exit`, so callers must invoke
/// `shutdown_once` from `RunEvent::Exit`. `Drop` is retained only as a fallback
/// for test runners and non-Tauri callers.
#[derive(Debug)]
pub(crate) struct SidecarLifecycleSupervisor {
    slot: Mutex<SidecarSlot>,
    stop_finished: Condvar,
    stop_child: StopChild,
}

impl SidecarLifecycleSupervisor {
    pub(crate) fn new(stop_child: StopChild) -> Self {
        Self {
            slot: Mutex::new(SidecarSlot::default()),
            stop_finished: Condvar::new(),
            stop_child,
        }
    }

    pub(crate) fn attach(&self, child: Child, lock_path: PathBuf) -> Result<(), String> {
        let mut slot = self
            .slot
            .lock()
            .map_err(|_| "sidecar lifecycle lock poisoned".to_string())?;
        if slot.stopping {
            return Err("sidecar lifecycle is stopping".to_string());
        }
        if slot.child.is_some() || slot.lock_path.is_some() {
            return Err("sidecar lifecycle already owns a process".to_string());
        }
        slot.child = Some(child);
        slot.lock_path = Some(lock_path);
        Ok(())
    }

    pub(crate) fn lock_path(&self) -> Result<Option<PathBuf>, String> {
        self.slot
            .lock()
            .map_err(|_| "sidecar lifecycle lock poisoned".to_string())
            .map(|slot| slot.lock_path.clone())
    }

    /// Retain the identity of an already healthy service without claiming
    /// ownership of another desktop process's child or identity file.
    pub(crate) fn attach_existing(&self, lock_path: PathBuf) -> Result<(), String> {
        let mut slot = self.slot.lock()
            .map_err(|_| "sidecar lifecycle lock poisoned".to_string())?;
        if slot.stopping {
            return Err("sidecar lifecycle is stopping".to_string());
        }
        if let Some(current) = &slot.lock_path {
            if current == &lock_path {
                return Ok(());
            }
            return Err("sidecar lifecycle already references another service".to_string());
        }
        slot.lock_path = Some(lock_path);
        Ok(())
    }

    /// Stops the currently attached Sidecar at most once.
    ///
    /// The slow stop runs outside the mutex. A concurrent second stop observes
    /// `stopping=true` and becomes an idempotent no-op; a new generation cannot
    /// attach until cleanup finishes.
    pub(crate) fn shutdown_once(&self) -> Result<bool, String> {
        let (mut child, lock_path, had_owned_state) = {
            let mut slot = self
                .slot
                .lock()
                .map_err(|_| "sidecar lifecycle lock poisoned".to_string())?;
            if slot.stopping {
                while slot.stopping {
                    slot = self
                        .stop_finished
                        .wait(slot)
                        .map_err(|_| "sidecar lifecycle lock poisoned".to_string())?;
                }
                return Ok(false);
            }
            let had_owned_state = slot.child.is_some() || slot.lock_path.is_some();
            if !had_owned_state {
                return Ok(false);
            }
            slot.stopping = true;
            (slot.child.take(), slot.lock_path.take(), had_owned_state)
        };

        let _reset_guard = StoppingResetGuard {
            slot: &self.slot,
            cv: &self.stop_finished,
        };
        let owns_process = child.is_some();
        if let Some(child) = child.as_mut() {
            (self.stop_child)(child, lock_path.as_ref());
        }
        if owns_process {
            if let Some(path) = lock_path.as_ref() {
                let _ = std::fs::remove_file(path);
            }
        }
        Ok(had_owned_state)
    }
}

impl Drop for SidecarLifecycleSupervisor {
    fn drop(&mut self) {
        let Ok(slot) = self.slot.get_mut() else {
            return;
        };
        let lock_path = slot.lock_path.take();
        let owns_process = slot.child.is_some();
        if let Some(mut child) = slot.child.take() {
            (self.stop_child)(&mut child, lock_path.as_ref());
        }
        if owns_process {
            if let Some(path) = lock_path {
                let _ = std::fs::remove_file(path);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::SidecarLifecycleSupervisor;
    use std::{
        process::Command,
        sync::atomic::{AtomicUsize, Ordering},
    };

    static STOP_CALLS: AtomicUsize = AtomicUsize::new(0);

    #[test]
    fn reused_service_retains_identity_without_removing_its_lock() {
        fn must_not_stop(_: &mut std::process::Child, _: Option<&std::path::PathBuf>) {
            panic!("a borrowed service must not be terminated");
        }
        let path = std::env::temp_dir().join(format!("supeiyin-reused-{}.lock", uuid::Uuid::new_v4()));
        std::fs::write(&path, b"other owner").unwrap();
        let supervisor = SidecarLifecycleSupervisor::new(must_not_stop);
        supervisor.attach_existing(path.clone()).unwrap();
        supervisor.attach_existing(path.clone()).unwrap();
        assert_eq!(supervisor.lock_path().unwrap(), Some(path.clone()));
        assert!(supervisor.shutdown_once().unwrap());
        assert!(path.exists());
        assert_eq!(supervisor.lock_path().unwrap(), None);
        supervisor.attach_existing(path.clone()).unwrap();
        drop(supervisor);
        assert!(path.exists());
        std::fs::remove_file(path).unwrap();
    }

    fn stop_test_child(child: &mut std::process::Child, _lock_path: Option<&std::path::PathBuf>) {
        STOP_CALLS.fetch_add(1, Ordering::SeqCst);
        let _ = child.kill();
        let _ = child.wait();
    }

    #[test]
    fn shutdown_is_idempotent_and_removes_the_owned_lock() {
        STOP_CALLS.store(0, Ordering::SeqCst);
        let supervisor = SidecarLifecycleSupervisor::new(stop_test_child);
        let lock_path =
            std::env::temp_dir().join(format!("supeiyin-lifecycle-{}.lock", uuid::Uuid::new_v4()));
        std::fs::write(&lock_path, b"owned").expect("create test lock");

        #[cfg(windows)]
        let child = Command::new("cmd")
            .args(["/c", "ping -n 30 127.0.0.1 > nul"])
            .spawn()
            .expect("spawn test child");
        #[cfg(not(windows))]
        let child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("spawn test child");

        supervisor
            .attach(child, lock_path.clone())
            .expect("attach child");

        assert!(supervisor.shutdown_once().expect("first shutdown"));
        assert!(!supervisor.shutdown_once().expect("second shutdown"));
        assert_eq!(STOP_CALLS.load(Ordering::SeqCst), 1);
        assert!(!lock_path.exists());
    }
}
