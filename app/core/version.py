"""应用版本号单一事实源（R4-D P2-14）。

背景：版本号原先散落在 `fpk/manifest`（打包元数据，部署后不在 APPDEST 里）与
`app/static/index.html` 的 `var V='...'`（静态资源 busting），`/api/health` 不回版本，
三处可以各改各的 —— 镜像仓库就出现过 manifest 停在 2.32.2 而源码已是 2.32.3。

约定：
- 这里是**唯一**需要手改的地方；
- `build_clean.py --check` 会断言 `manifest` 与 `index.html` 的版本与本文件一致，
  不一致直接拒绝打包（PROBLEM → CHECK FAILED）；
- `api/runtime.py:health()` 与 `services/xunlei_trash.py` 的 UA 都从这里取。
"""

VERSION = "2.33.2"
