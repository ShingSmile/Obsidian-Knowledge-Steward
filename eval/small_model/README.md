# M4 小模型：在 Mac 上训练和预测

这一步在你的 Mac 上跑：拿强模型对章节对的判断，微调一个本机的小模型（重排模型 `BAAI/bge-reranker-v2-m3`，加上“不动 / 互链 / 交给强模型”三类的输出），再给要预测的章节对打分。拷回开发机的只有编号和分数，没有笔记正文；训练出的模型只留在 Mac 上。

## 前提

- Apple 芯片的 Mac，macOS 15 或更新（M4 的 Mac 都满足）。
- Python 3.11 或更新，要 Apple 芯片原生的版本（python.org 的安装包、Homebrew 的 `python@3.12`、或 arm64 的 conda 都行）。脚本会自己找；想指定就在命令前加 `PYTHON=/路径/python3.12`。
- 磁盘至少空 8 GB：依赖约 1 GB，基座模型约 2.3 GB（放在 `~/.cache/huggingface/`），每次训练存一份模型约 2.3 GB。
- 内存 32 GB 够用；训练时关掉占内存大的程序。
- 第一次运行要联网：装 PyTorch 等依赖（几百 MB），下载基座模型（约 2.3 GB）。以后不用再下。
- 仓库先 `git pull` 到开发机告诉你的那个提交。

## 三步（在仓库根目录运行）

**1. 冒烟**（不需要训练包；5–10 分钟，第一次另加下载时间）：

```bash
bash scripts/small_model_train.sh smoke
```

最后一行是“冒烟通过”就行。它确认环境、设备（应该是 `mps`）、内存，并量出训练和预测的速度。把它说的 `data/private/m4/out/smoke-<时间>.json` 拷回开发机（只有数字），全量要多久由开发机这边按它算。没通过就把终端里的报错整段发回来。（可选：训练包已经在手上时，加 `--bundle data/private/m4/train_bundle.tar.gz` 会顺便检查训练包，并直接打印全量预计多久。）

**2. 全量训练**（训练包准备好之后；可能要几个小时）：

先把训练包放到 `data/private/m4/train_bundle.tar.gz`（含笔记正文，自己拷过来，不要经过 GitHub），再运行：

```bash
caffeinate -i bash scripts/small_model_train.sh train --bundle data/private/m4/train_bundle.tar.gz
```

`caffeinate -i` 让电脑跑的时候不睡眠。每 20 批打印一次进度和这一轮还要多久。

**3. 拷回开发机**：结束时会列出要拷的文件，都在 `data/private/m4/out/<运行编号>/` 下：

- `train_log.json`
- `predictions-val.jsonl` 和每个 `predictions-<名字>.jsonl`

拷到开发机仓库里同样的位置。这些文件都不含笔记正文。同一目录下的 `model/` 是训练好的模型：**只留在这台 Mac 上，不要上传、不要提交、不要拷走。**

## 接进线上分析（M4d，默认关）

打开以后，每篇笔记发初判之前先让本机的小模型看一遍：一个新章节的候选全部有把握，这一节就不调强模型（有把握的标准是开发机出数时定的阈值，写在 `routing.json` 里）。模型用到才加载，空闲 5 分钟释放。出任何问题（没装依赖、找不到模型或参数文件、对不上、加载或打分出错、超时）这一篇就全部交给强模型，分析照常完成。

1. 后端环境装上 PyTorch 和 transformers（版本和训练时同一个文件）：`bash scripts/install_backend.sh --small-model`
2. 把开发机给你的 `routing.json`（只有温度、阈值这些数字，不含正文）拷进训练出的模型目录，和模型文件放在一起：`data/private/m4/out/<运行编号>/model/routing.json`。
3. 核对线上跑的就是评测过的那个模型，顺便量加载时间（几分钟）：

   ```bash
   backend/.venv/bin/python eval/small_model/check_scorer.py --model-dir data/private/m4/out/<运行编号>/model
   ```

   最后一行是“通过”就行；把整段输出发回开发机（只有数字）。
4. 在 `backend/.env` 里加两行，重启后端：

   ```
   KS_RELATION_SMALL_MODEL=on
   KS_RELATION_SMALL_MODEL_DIR=<模型目录的绝对路径>
   ```

   可选：`KS_RELATION_SMALL_MODEL_RULE=none_only`（只接“不动”，默认 `none_link` 不动和互链都接）；`KS_RELATION_SMALL_MODEL_IDLE_S=600`（空闲多少秒释放模型，默认 300）。关掉：删掉这几行或写 `KS_RELATION_SMALL_MODEL=off`，重启后端。

用了一阵之后，`backend/.venv/bin/python eval/writeback/usage_report.py` 的第八节是线上实测：小模型看了多少新章节、接走多少、本地用了几秒、退回过几次和原因。

## 常见问题

- **下载慢或连不上 HuggingFace**：命令前加镜像，`HF_ENDPOINT=https://hf-mirror.com bash scripts/small_model_train.sh smoke ...`。下载中断了直接重跑同一条命令，会接着下。
- **装依赖慢**：命令前加 `PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`。
- **内存不够**（报 out of memory）：脚本会提示，按顺序试，每次在原命令后面加参数：
  1. `--batch-size 1 --grad-accum 16`（每批少放一对，效果不变，慢一些）
  2. `--activation-checkpointing`（省内存，慢约三成）
  3. `--max-length 512`（长的章节截得更多，最后才用）
- **设备显示 cpu 而不是 mps**：冒烟会说原因。多半是 Python 不是 Apple 芯片原生的：删掉 `.venv-train`，换原生的 Python 重跑（`PYTHON=/opt/homebrew/bin/python3.12 bash scripts/small_model_train.sh smoke ...`）。
- **加载模型时出现一张 LOAD REPORT 表，`classifier.out_proj` 那两行写着 MISMATCH**：正常。原来的模型只输出 1 个分数，这里换成 3 类，输出层是新建的。
- **中途出错或按了 Ctrl+C**：没跑完的输出目录名字以 `.partial` 结尾，删掉重跑。名字不带 `.partial` 的才是跑完的。
- **提示训练包格式版本对不上**：`git pull` 到和开发机同一个提交再跑。
