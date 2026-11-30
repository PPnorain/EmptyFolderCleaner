# 文件夹清理器（EmptyFolderCleaner）

Windows 11 便携版小工具：找一个文件夹，扫描并清理其中的**空文件夹**、**递归空文件夹**、**重复文件**和**照片**。无需安装，双击 exe 即可运行。

## 功能

| 标签页 | 说明 |
| --- | --- |
| 普通空文件夹 | 目录里没有任何子项（隐藏文件也算子项），根目录本身不会被列出 |
| 递归空文件夹 | 整棵子树只有文件夹、没有任何文件；只列出最上层，勾选后删除整棵空目录树 |
| 重复文件 | 按文件大小 + 首/中/尾内容指纹分组，每组**保留修改时间最新**的文件，其余作为待删除项 |
| 照片 | 按常见图片扩展名扫描，包括 JPG/PNG/GIF/WebP/HEIC/AVIF 及常见相机 RAW 格式 |

通用能力：

- 后台线程扫描与删除，实时显示进度条、当前路径和耗时。
- 表格点击表头排序；大小、修改时间按真实数值排序。
- 右键菜单「打开所在文件夹」会在资源管理器中打开并**选中对应文件**。
- 删除优先移入回收站（可恢复）；失败时才询问是否永久删除，默认选「否」。
- 删除前二次复核：空目录必须仍为空、递归空目录子树必须仍无文件、文件必须仍存在。
- 跳过 junction / 符号链接等重解析点，避免递归循环和误删。

## 运行

### 方式一：直接运行（推荐）

到 [Releases](../../releases) 下载 `EmptyFolderCleaner.exe`，双击运行。单文件，不需要 Python 环境。

### 方式二：从源码运行

需要 Python 3.10 及以上版本。

```bash
pip install -r requirements.txt
python empty_folder_cleaner.py
```

## 自己打包 exe

```bash
pip install -r requirements-dev.txt
python -m PyInstaller --onefile --windowed --clean --noconfirm --name EmptyFolderCleaner empty_folder_cleaner.py
```

Windows 用户也可以直接双击 `build.bat`，生成的单文件程序在 `dist/EmptyFolderCleaner.exe`。打包前请先关闭正在运行的旧版 exe，否则可能被系统锁定。

## 使用提示

1. 在顶部输入或点「浏览…」选择要检查的根目录。
2. 点「扫描空文件夹」或「扫描重复文件」/「扫描照片」。
3. 勾选结果，或点「删除本类全部」；重复文件默认保留每组最新的文件。
4. 确认弹窗会列出待删除路径，默认选「否」，确认后才执行。
5. 删除完成后会自动重新扫描，父目录变空后会再次出现。

## 关于重复文件判定的说明

为了在大量文件上保持速度，程序采用两级筛选：先按文件大小分组，再对候选文件读取**首/中/尾各 256 KB** 计算 blake2b 指纹。因此判定依据是「大小 + 采样指纹」，而不是逐字节比对。不同文件在采样位置完全相同的概率极低，但如果你需要严格逐字节校验，请在删除前自行核对文件内容。删除的文件优先进入回收站，可随时恢复。

## 项目结构

```text
EmptyFolderCleaner/
├── empty_folder_cleaner.py   # 全部源码（单文件程序）
├── requirements.txt          # 运行依赖
├── requirements-dev.txt      # 打包依赖
├── build.bat                 # Windows 一键打包脚本
├── EmptyFolderCleaner.spec   # PyInstaller 配置
├── LICENSE                   # MIT 许可证
├── THIRD_PARTY_NOTICES.md    # 第三方依赖许可证说明
└── README.md
```

## 许可

本项目采用 [MIT License](LICENSE)，由 PPnorain 维护。

打包发布的 exe 还包含第三方依赖（PySide6/Qt、Python、PyInstaller 等），它们的许可证不受本项目 MIT 许可覆盖，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
