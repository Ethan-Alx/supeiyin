use serde::Serialize;
use std::path::PathBuf;

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct ValidatedDropPath {
    path: String,
}

#[tauri::command]
pub(crate) fn validate_dropped_paths(paths: Vec<String>) -> Result<Vec<ValidatedDropPath>, String> {
    if paths.is_empty() {
        return Err("没有检测到拖入的文件".to_string());
    }
    if paths.len() > 2 {
        return Err("一次最多拖入一个音频和一个原稿".to_string());
    }
    paths
        .into_iter()
        .map(|raw| {
            if raw.trim().is_empty() {
                return Err("拖入路径为空".to_string());
            }
            let path = PathBuf::from(&raw);
            if !path.is_absolute() {
                return Err(format!("拖入路径不是绝对路径：{raw}"));
            }
            let metadata = std::fs::metadata(&path)
                .map_err(|_| format!("拖入文件不存在或无法读取：{}", path.display()))?;
            if !metadata.is_file() {
                return Err(format!("拖入项目不是普通文件：{}", path.display()));
            }
            std::fs::File::open(&path)
                .map_err(|_| format!("拖入文件存在但无法读取：{}", path.display()))?;
            Ok(ValidatedDropPath {
                path: path.to_string_lossy().to_string(),
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::validate_dropped_paths;

    #[test]
    fn accepts_absolute_regular_files_and_rejects_directories() {
        let root =
            std::env::temp_dir().join(format!("supeiyin-drop-validation-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).expect("create drop test root");
        let file = root.join("原稿 ü.txt");
        std::fs::write(&file, b"test").expect("create drop test file");

        let accepted = validate_dropped_paths(vec![file.to_string_lossy().to_string()])
            .expect("accept regular file");
        assert_eq!(accepted.len(), 1);

        let error = validate_dropped_paths(vec![root.to_string_lossy().to_string()])
            .expect_err("reject directory");
        assert!(error.contains("不是普通文件"));
        let _ = std::fs::remove_file(file);
        let _ = std::fs::remove_dir(root);
    }
}
