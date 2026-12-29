//! 不依赖桌面焦点的 Windows 磁盘、原子保存、图片及原生权限测试。
use super::*;
use std::fs;
use std::io::{Cursor, Read};

fn target(path: &str) -> Target {
    Target {
        source: Source::Local,
        owner: Uuid::new_v4(),
        file: Reference {
            collection: Collection::Workspaces,
            id: Uuid::new_v4(),
            kind: Kind::File,
            path: path.into(),
            version: Some("version".into()),
            upload_id: None,
        },
    }
}

#[test]
fn structured_target_and_type_policy() {
    let mut item = target("光影/天空 #1.PNG");
    assert!(item.validate(Action::Open).is_ok());
    let actual = format!(
        "projects/{}/{}/{}",
        item.owner, item.file.id, item.file.path
    );
    assert!(paths::workspace(Path::new(r"C:\Root"), &item, &actual).is_ok());
    assert!(paths::workspace(
        Path::new(r"C:\Root"),
        &item,
        &actual.replace("projects", "sessions")
    )
    .is_err());
    assert!(paths::workspace(
        Path::new(r"C:\Root"),
        &item,
        &actual.replace("天空", "其他")
    )
    .is_err());
    assert_eq!(
        paths::association(Path::new("光影/天空.PNG")),
        Association::Ordinary
    );
    assert_eq!(
        paths::association(Path::new("模型.blend")),
        Association::Confirm
    );
    for path in [
        "scene.exe",
        "job.py",
        "a.bat",
        "url.url",
        "a.txt.lnk",
        "tmp.ps1",
        "readme",
        "b.js",
        "a.scr",
    ] {
        assert_eq!(paths::association(Path::new(path)), Association::Blocked);
    }
    for path in [
        "../abc",
        "x/./abc",
        "D:/a",
        r"\\somewhere\share",
        "dir/CON.txt",
        "file:stream",
        "test.",
    ] {
        assert!(target(path).validate(Action::Reveal).is_err());
    }
    assert!(target("memory/MEMORY.md").validate(Action::Open).is_err());
    item.source = Source::Cloud;
    assert!(item.validate(Action::Open).is_err());
    assert!(item.validate(Action::CopyPath).is_err());
    assert!(item.validate(Action::Reveal).is_err());
    assert!(item.validate(Action::Save).is_ok());
    let url = item.download_url("http://127.0.0.1:5000").unwrap();
    assert!(url.path().starts_with("/api/cloud/workspaces/"));
    assert_eq!(url.query_pairs().next().unwrap().1, item.file.path);
    item.file.version = None;
    assert!(item.validate(Action::Save).is_err());
}

#[test]
fn locked_path_and_destination_protection() {
    let root = tempfile::tempdir().unwrap();
    let project = root.path().join("projects/owner/project");
    fs::create_dir_all(project.join("memory")).unwrap();
    fs::create_dir_all(project.join("user_upload")).unwrap();
    let path = project.join("场景 #1.txt");
    fs::write(&path, b"abc").unwrap();
    let held = HeldPath::acquire(&path, false).unwrap();
    assert!(fs::rename(&path, project.join("moved")).is_err());
    assert!(HeldPath::acquire(&project, true).is_ok());
    assert!(paths::destination(&path, root.path(), Some(&path)).is_err());
    for reserved in ["memory/note.md", "user_upload/scene.txt"] {
        assert!(paths::destination(&project.join(reserved), root.path(), Some(&path)).is_err());
    }
    assert!(paths::destination(&project.join("新名称.txt"), root.path(), Some(&path)).is_ok());
    drop(held);
    fs::hard_link(&path, project.join("link")).unwrap();
    assert!(HeldPath::acquire(&path, false).is_err());
}

#[test]
fn cancelled_or_partial_copy_preserves_destination() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("素材 #1.png");
    fs::write(&path, b"untouched").unwrap();
    let flag = AtomicBool::new(false);
    assert!(transfer::save(&path, Source::Local, 4, Cursor::new(b"abc"), &flag, |_| {}).is_err());
    assert!(transfer::save(&path, Source::Local, 2, Cursor::new(b"abc"), &flag, |_| {}).is_err());
    let cancelled = transfer::save(
        &path,
        Source::Local,
        2_000_000,
        std::io::repeat(1).take(2_000_000),
        &flag,
        |p| {
            if p.written > 0 {
                flag.store(true, Ordering::Release);
            }
        },
    );
    assert_eq!(cancelled.unwrap_err(), transfer::CANCELLED);
    assert_eq!(fs::read(&path).unwrap(), b"untouched");
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    flag.store(false, Ordering::Release);
    transfer::save(&path, Source::Local, 3, Cursor::new(b"xyz"), &flag, |_| {}).unwrap();
    assert_eq!(fs::read(&path).unwrap(), b"xyz");
}

#[test]
fn cloud_export_preserves_origin_and_rejects_concurrent_change() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("cloud.txt");
    let flag = AtomicBool::new(false);
    transfer::save(&path, Source::Cloud, 3, Cursor::new(b"abc"), &flag, |_| {}).unwrap();
    assert_eq!(fs::read(&path).unwrap(), b"abc");
    assert!(
        fs::read_to_string(format!("{}:Zone.Identifier", path.display()))
            .unwrap()
            .contains("ZoneId=3")
    );
    let result = transfer::save(&path, Source::Local, 1, Cursor::new(b"z"), &flag, |p| {
        if p.written == 0 {
            fs::write(&path, b"changed").unwrap();
        }
    });
    assert!(result.is_err());
    assert_eq!(fs::read(&path).unwrap(), b"changed");
    let dest = transfer::Destination::select(&path).unwrap();
    let changed = dest.write(
        Source::Local,
        3,
        Cursor::new(b"new"),
        &flag,
        |_| {},
        || Err("保存期间源文件已变化".into()),
    );
    assert!(changed.is_err());
    assert_eq!(fs::read(&path).unwrap(), b"changed");
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[test]
#[ignore = "向临时目录流式保存并核对 501 MiB"]
fn large_file() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("大型模型 #2.blend");
    let length = 501 * 1024 * 1024;
    let mut last = 0;
    transfer::save(
        &path,
        Source::Local,
        length,
        std::io::repeat(41).take(length),
        &AtomicBool::new(false),
        |p| {
            assert!(p.written >= last);
            last = p.written;
        },
    )
    .unwrap();
    assert_eq!(last, length);
    let mut data = fs::File::open(&path).unwrap();
    assert_eq!(data.metadata().unwrap().len(), length);
    let mut buf = vec![0; 1024 * 1024];
    loop {
        let read = data.read(&mut buf).unwrap();
        if read == 0 {
            break;
        }
        assert!(buf[..read].iter().all(|&b| b == 41));
    }
}

#[test]
fn clipboard_uses_pixels_instead_of_text_or_a_filename() {
    let image = image::RgbaImage::from_pixel(3, 2, image::Rgba([180, 70, 99, 220]));
    let mut png = Cursor::new(Vec::new());
    image.write_to(&mut png, image::ImageFormat::Png).unwrap();
    let rgba = transfer::decode(png.into_inner()).unwrap();
    assert_eq!((rgba.width, rgba.height), (3, 2));
    assert_eq!(rgba.bytes.as_ref(), image.as_raw());
    assert!(transfer::decode(b"invalid".to_vec()).is_err());
}
