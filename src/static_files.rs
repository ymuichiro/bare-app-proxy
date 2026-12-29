use crate::{
    config,
    error::{ApiError, ApiResult},
};
use std::{
    path::{Path, PathBuf},
    sync::Arc,
};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

pub struct StaticFiles {
    root: PathBuf,
    slots: Arc<Semaphore>,
}
pub struct StaticFile {
    pub file: tokio::fs::File,
    pub length: u64,
    pub mime: String,
    pub cache: &'static str,
    pub _permit: OwnedSemaphorePermit,
}
impl StaticFiles {
    pub fn new(cfg: &config::Assets) -> Self {
        Self {
            root: cfg.directory.clone(),
            slots: Arc::new(Semaphore::new(cfg.max_in_flight)),
        }
    }
    pub async fn open(&self, relative: &str, shell: bool) -> ApiResult<StaticFile> {
        let permit = self
            .slots
            .clone()
            .try_acquire_owned()
            .map_err(|_| ApiError::retry(503, "static_busy", 1))?;
        let path = self.regular_asset_path(relative).await?;
        let file = tokio::fs::File::open(&path)
            .await
            .map_err(|_| ApiError::new(404, "asset_not_found"))?;
        let metadata = file
            .metadata()
            .await
            .map_err(|_| ApiError::new(404, "asset_not_found"))?;
        if !metadata.is_file() {
            return Err(ApiError::new(404, "asset_not_found"));
        }
        let mime = mime_guess::from_path(&path)
            .first_or_octet_stream()
            .essence_str()
            .to_owned();
        let hashed = !shell
            && relative.starts_with("assets/")
            && Path::new(relative)
                .file_stem()
                .and_then(|s| s.to_str())
                .is_some_and(|n| n.rsplit_once('-').is_some_and(|(_, h)| h.len() >= 8));
        Ok(StaticFile {
            file,
            length: metadata.len(),
            mime,
            cache: if hashed {
                "public, max-age=31536000, immutable"
            } else {
                "no-cache"
            },
            _permit: permit,
        })
    }

    async fn regular_asset_path(&self, relative: &str) -> ApiResult<PathBuf> {
        let not_found = || ApiError::new(404, "asset_not_found");
        // The URI was canonicalized at ingress. Check the filesystem without following links.
        if relative.is_empty()
            || relative
                .split('/')
                .any(|part| part.is_empty() || part.starts_with('.'))
            || relative.ends_with(".map")
        {
            return Err(not_found());
        }
        let mut path = self.root.clone();
        let mut parts = Path::new(relative).components().peekable();
        while let Some(part) = parts.next() {
            let std::path::Component::Normal(part) = part else {
                return Err(not_found());
            };
            path.push(part);
            let metadata = tokio::fs::symlink_metadata(&path)
                .await
                .map_err(|_| not_found())?;
            // Opening a named pipe can wait for another process. Require a regular file first.
            let expected_type = if parts.peek().is_some() {
                metadata.is_dir()
            } else {
                metadata.is_file()
            };
            if !expected_type {
                return Err(not_found());
            }
        }
        Ok(path)
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::symlink, process::Command};
    use tokio::io::AsyncReadExt;

    struct AssetDirectory(PathBuf);

    impl Drop for AssetDirectory {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[tokio::test]
    async fn entry_serves_the_versioned_stylesheet_without_public_notices() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("public");
        let files = StaticFiles::new(&config::Assets {
            directory: root,
            index_file: "index.html".into(),
            url_prefix: "/static/".into(),
            spa_prefixes: Vec::new(),
            max_in_flight: 2,
        });
        let mut index = files.open("index.html", true).await.unwrap();
        let mut html = String::new();
        index.file.read_to_string(&mut html).await.unwrap();
        let path = "vendor/notelligent-ui/notelligent-ui.css";
        assert!(html.contains(&format!("href=\"/static/{path}\"")));
        assert!(!html.contains("<script"));
        let mut asset = files.open(path, false).await.unwrap();
        assert_eq!(asset.mime, "text/css");
        assert_eq!(asset.cache, "no-cache");
        let mut contents = Vec::new();
        asset.file.read_to_end(&mut contents).await.unwrap();
        assert_eq!(
            contents,
            include_bytes!("../public/vendor/notelligent-ui/notelligent-ui.css")
        );
        drop(asset);
        assert!(files
            .open("vendor/notelligent-ui/README.md", false)
            .await
            .is_err());
        assert!(files
            .open("vendor/notelligent-ui/SHA256SUMS", false)
            .await
            .is_err());
        assert!(files
            .open("vendor/notelligent-ui/notelligent-ui.mjs", false)
            .await
            .is_err());
        assert!(files
            .open("vendor/notelligent-ui/notelligent-ui.d.mts", false)
            .await
            .is_err());
    }

    #[tokio::test]
    async fn opens_only_regular_assets_in_real_directories() {
        let path = std::env::temp_dir().join(format!("bap-assets-{}", crate::crypto::random_id()));
        fs::create_dir(&path).unwrap();
        let root = AssetDirectory(path);
        fs::create_dir(root.0.join("nested")).unwrap();
        fs::write(root.0.join("nested/content.txt"), b"static fixture").unwrap();
        symlink("nested/content.txt", root.0.join("file-link.txt")).unwrap();
        symlink("nested", root.0.join("directory-link")).unwrap();
        assert!(Command::new("mkfifo")
            .arg(root.0.join("pipe"))
            .status()
            .unwrap()
            .success());

        let files = StaticFiles::new(&config::Assets {
            directory: root.0.clone(),
            index_file: "index.html".into(),
            url_prefix: "/static/".into(),
            spa_prefixes: Vec::new(),
            max_in_flight: 1,
        });
        // Check the decision made before opening so a regression cannot block the test on a pipe.
        for relative in [
            "nested",
            "file-link.txt",
            "directory-link/content.txt",
            "pipe",
        ] {
            let error = files.regular_asset_path(relative).await.unwrap_err();
            assert_eq!(
                (error.status, error.code),
                (404, "asset_not_found"),
                "{relative}"
            );
        }
        let mut asset = files.open("nested/content.txt", false).await.unwrap();
        let mut contents = Vec::new();
        asset.file.read_to_end(&mut contents).await.unwrap();
        assert_eq!(asset.length, contents.len() as u64);
        assert_eq!(contents, b"static fixture");
    }
}
