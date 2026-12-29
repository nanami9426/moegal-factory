fn main() {
    let app = tauri_build::AppManifest::new().commands(&[
        "desktop_state",
        "desktop_action",
        "native_file",
        "cancel_native_save",
        "reveal_saved",
    ]);
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(app))
        .expect("无法生成桌面权限清单");
}
