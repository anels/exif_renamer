# exif_renamer

基于 EXIF/元数据的拍摄时间，批量重命名照片和视频文件。

## 功能

- 支持 jpg、jpeg、heic、cr2、png、mp4、mov。
- 照片优先使用 EXIF `DateTimeOriginal`，其次 `DateTime`；有相机厂商和型号时追加到文件名。
- 视频使用 ffprobe 读到的 `creation_time`，并转换为本机时区。
- 读不到元数据时，回退到文件创建/修改时间中较早的一个。
- 文件被**移动**到原目录下的 `renamed` 子文件夹，子目录会递归处理。
- 同名文件按原文件名顺序追加 `-1`、`-2` 序号，避免覆盖。
- 隐藏文件（如 macOS 的 `._` 文件）会被跳过；有文件移动失败时会继续处理其余文件，并以退出码 1 结束。
- 每次移动都会立即写入日志 `rename_<时间戳>.log`（位于脚本所在目录；不可写时回退到当前目录，再不可写则只输出到控制台），这是原文件名的唯一记录。
- `--organize`：不重命名，改为把 `renamed` 结果按旅行分文件夹（见下节）。

文件名格式：`2024-06-01 12.00.00 Canon_EOS_R5.jpg`

## 安装

需要 [uv](https://docs.astral.sh/uv/) 和 ffmpeg：

```
# Windows
scoop install uv ffmpeg
# Mac
brew install uv ffmpeg

uv sync
```

## 使用

```
uv run exif-renamer -p <目录路径> [-v]
```

- `-p` / `--path`：必填，要处理的目录。
- `-v` / `--verbose`：额外提示没有拍摄时间的文件。

## 旅行整理（organize）

重命名之后，把 `renamed` 结果按旅行归档成“日期 + 目的地”文件夹：

```
uv run exif-renamer -p <目录路径> --organize            # dry-run，只打印移动计划
uv run exif-renamer -p <目录路径> --organize --apply    # 真正移动
```

- 只处理 `renamed` 文件夹里的照片和视频（jpg/jpeg/heic/cr2/png/mp4/mov），且只处理该层直接文件；视频按 creation_time 参与分段（没有 GPS，时间按运行机器的时区），没有拍摄时间的文件原地不动。
- 按拍摄时间切段，默认间隔超过 24 小时算新一段（`--gap-hours` 可调，仅 `--organize` 可用）。
- 取段内最靠近 GPS 中位数的照片位置，用 reverse_geocoder 离线反查城市名，文件夹命名 `2024-06-01 to 06-05 Las Vegas`；
  没有 GPS 时退化为纯日期 `2024-06-01`，只有一天时只写日期。
- 城市名是英文，取离该位置最近的城镇，不一定是所属大城市。
- 城市数据集随 reverse_geocoder 一起安装，查询完全离线。
- 同一天的多段如果城市也相同，会放进同一个文件夹。
- 每次运行只对还留在 `renamed` 里的照片分段，不会并入已有的旅行；建议导入全部照片后再加 `--apply`。
- 旧版本用“到”生成的旅行文件夹不会被改名，也不会和新命的“to”文件夹合并。
- 有照片移动失败时会继续处理其余照片，并以退出码 1 结束。
- 每次移动立即写日志 `organize_<时间戳>.log`（脚本所在目录；不可写时回退到当前目录或仅控制台）；dry-run 不动任何文件。

## 开发

```
uv run python -m unittest discover -s tests -t .
uv run --extra dev flake8
```

## 时区说明

视频的 `creation_time` 通过 `astimezone()` 转成运行本工具的机器的时区。在其他时区拍摄的视频会按处理机器的时区命名，而不是拍摄地时区。
