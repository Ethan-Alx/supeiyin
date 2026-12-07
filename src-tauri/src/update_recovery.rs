use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use uuid::Uuid;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RecoveryOutcome {
    Committed,
    Restored,
}

fn copy_tree(source: &Path, destination: &Path) -> io::Result<()> {
    fs::create_dir_all(destination)?;
    for entry in fs::read_dir(source)? {
        let entry = entry?;
        let file_type = entry.file_type()?;
        let target = destination.join(entry.file_name());
        if file_type.is_symlink() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "update backup contains a symbolic link: {}",
                    entry.path().display()
                ),
            ));
        }
        if file_type.is_dir() {
            copy_tree(&entry.path(), &target)?;
        } else if file_type.is_file() {
            fs::copy(entry.path(), target)?;
        } else {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "update backup contains an unsupported entry: {}",
                    entry.path().display()
                ),
            ));
        }
    }
    Ok(())
}

fn absolute_existing(path: &Path, label: &str) -> io::Result<PathBuf> {
    if !path.is_absolute() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("{label} path must be absolute"),
        ));
    }
    path.canonicalize().map_err(|error| {
        io::Error::new(
            error.kind(),
            format!("{label} path is unavailable ({}): {error}", path.display()),
        )
    })
}

pub fn recover_if_pending(
    sentinel: &Path,
    backup: &Path,
    install: &Path,
) -> io::Result<RecoveryOutcome> {
    if !sentinel.exists() {
        return Ok(RecoveryOutcome::Committed);
    }
    let backup = absolute_existing(backup, "backup")?;
    let install_absolute = if install.exists() {
        absolute_existing(install, "install")?
    } else {
        if !install.is_absolute() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "install path must be absolute",
            ));
        }
        install.to_path_buf()
    };
    if backup.starts_with(&install_absolute) || install_absolute.starts_with(&backup) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "backup and install paths must not be nested",
        ));
    }
    let parent = install_absolute.parent().ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "install path must have a parent directory",
        )
    })?;
    fs::create_dir_all(parent)?;
    let nonce = Uuid::new_v4();
    let restore = parent.join(format!(".supeiyin-update-restore-{nonce}"));
    let displaced = parent.join(format!(".supeiyin-update-failed-{nonce}"));
    copy_tree(&backup, &restore)?;

    let had_install = install_absolute.exists();
    if had_install {
        if let Err(error) = rename_with_retry(&install_absolute, &displaced) {
            let _ = fs::remove_dir_all(&restore);
            return Err(error);
        }
    }
    if let Err(error) = rename_with_retry(&restore, &install_absolute) {
        if had_install {
            let _ = rename_with_retry(&displaced, &install_absolute);
        }
        let _ = fs::remove_dir_all(&restore);
        return Err(error);
    }
    // Commit recovery by removing the sentinel first so a locked file inside
    // the failed directory can never trigger repeated overwrite rollbacks.
    fs::remove_file(sentinel)?;
    if displaced.exists() {
        let _ = fs::remove_dir_all(&displaced);
    }
    Ok(RecoveryOutcome::Restored)
}

fn rename_with_retry(from: &Path, to: &Path) -> io::Result<()> {
    let mut last_error: Option<io::Error> = None;
    for attempt in 0..8 {
        match fs::rename(from, to) {
            Ok(()) => return Ok(()),
            Err(error) => {
                last_error = Some(error);
                std::thread::sleep(std::time::Duration::from_millis(250 * (attempt + 1)));
            }
        }
    }
    Err(last_error.unwrap_or_else(|| io::Error::other("rename failed")))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use uuid::Uuid;

    fn temp_root(label: &str) -> std::path::PathBuf {
        std::env::temp_dir().join(format!("supeiyin-{label}-{}", Uuid::new_v4()))
    }

    #[test]
    fn committed_transaction_never_restores_the_old_tree() {
        let root = temp_root("update-commit");
        let backup = root.join("previous-install");
        let install = root.join("install");
        let sentinel = root.join("pending.marker");
        fs::create_dir_all(&backup).unwrap();
        fs::create_dir_all(&install).unwrap();
        fs::write(backup.join("app.exe"), b"old").unwrap();
        fs::write(install.join("app.exe"), b"new").unwrap();

        let outcome = recover_if_pending(&sentinel, &backup, &install).unwrap();

        assert_eq!(outcome, RecoveryOutcome::Committed);
        assert_eq!(fs::read(install.join("app.exe")).unwrap(), b"new");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn pending_transaction_restores_exact_previous_tree_and_is_retry_safe() {
        let root = temp_root("update-rollback");
        let backup = root.join("previous-install");
        let install = root.join("install");
        let sentinel = root.join("pending.marker");
        fs::create_dir_all(backup.join("resources")).unwrap();
        fs::create_dir_all(&install).unwrap();
        fs::write(backup.join("app.exe"), b"old").unwrap();
        fs::write(
            backup.join("resources").join("manifest.json"),
            b"old manifest",
        )
        .unwrap();
        fs::write(install.join("app.exe"), b"partial new").unwrap();
        fs::write(install.join("new-only.dll"), b"partial").unwrap();
        fs::write(&sentinel, b"3.0.0\r\n").unwrap();

        let outcome = recover_if_pending(&sentinel, &backup, &install).unwrap();

        assert_eq!(outcome, RecoveryOutcome::Restored);
        assert_eq!(fs::read(install.join("app.exe")).unwrap(), b"old");
        assert!(!install.join("new-only.dll").exists());
        assert_eq!(
            fs::read(install.join("resources").join("manifest.json")).unwrap(),
            b"old manifest"
        );
        assert!(!sentinel.exists());
        assert_eq!(
            recover_if_pending(&sentinel, &backup, &install).unwrap(),
            RecoveryOutcome::Committed
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn rollback_refuses_a_backup_nested_inside_the_install_tree() {
        let root = temp_root("update-path-safety");
        let install = root.join("install");
        let backup = install.join("backup");
        let sentinel = root.join("pending.marker");
        fs::create_dir_all(&backup).unwrap();
        fs::write(&sentinel, b"pending").unwrap();

        let error = recover_if_pending(&sentinel, &backup, &install).unwrap_err();

        assert!(error.to_string().contains("must not be nested"));
        fs::remove_dir_all(root).unwrap();
    }
}
