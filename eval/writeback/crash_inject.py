"""E4b2 在编造的小库上用真实的后端代码、真实的进程跑分析任务（对话和向量都指到本机的假模型服务）。

    backend/.venv/bin/python eval/writeback/crash_inject.py baseline --work <新的空目录> [--passes 2]

第一段只有 `baseline`：不出故障地跑几遍（默认 2 遍），每一遍都用全新的目录，核对任务做完、出了提案、三种对话调用
（初判、查证、互链取舍）都出现、假服务收到的请求数和账本里真的发出去的行数相等，再核对各遍的请求哈希序列和
（规范化后的）提案逐项相同。第二段（E4a、E4b1 提交之后）在这个框架上加 `reuse`（不改再跑、改一节再跑）和
`inject`（每次对话调用的三个时刻各杀一次进程、再恢复），见 E4b2 卡第 3、4 节。

做法（卡第 2 节）：

- `--work` 下先建 `seed/`：脚本自己生成的小库（`build_vault`：13 篇编造的旧笔记，做成 git 仓库，提交自带身份和固定的
  日期），用一个子进程同步好线上索引和向量缓存（`_child warmup`，向量指到假服务），然后才把新笔记
  （`NEW_NOTE`，6 个合格章节，不进 git）写进库里。之后每一遍把 `seed/` 的库和线上数据目录整个复制到
  `<work>/<这一遍的名字>/`（`open_pass`），产品库是新的。
- 每一遍起一个新的假服务（`fake_model_server.FakeModelServer`，请求记录在这一遍的 `server.jsonl`），再起一个子进程
  （`_child analyze`，`run_child`）：像后端启动那样建 `AnalysisJobRunner`、`mark_interrupted()`，提交新笔记、等它结束。
  子进程的环境变量从头组（`child_env`），只继承 PATH、HOME 和语言设置：不读 `backend/.env`，不调任何真实的模型或
  向量接口。分析的配置照线上现状：初判不带推理（b_v3），查证开着，互链取舍带思考（link_select_v1）；并发固定为 1，
  `KS_RELATION_JUDGE_CACHE=on`（E4a 之前没有代码读它）。
- 子进程用 `PYTHONPATH=<本仓库>/backend`，加载的是这个脚本所在仓库的后端代码。

为什么复制同一份 `seed/` 而不是每一遍重建索引：库里章节的 `section_id` 是对建索引时笔记的绝对路径算的哈希，召回在
分数相同时按它排先后；各遍共用同一份索引，候选的先后（也就是请求体）才逐字节相同。所以请求哈希和提案只在同一次运行
（同一份 `seed/`）的各遍之间可比：换一个 `--work` 再跑，seed 的路径变了，分数相同的候选可能换了先后（实测两次运行
11 个请求里有 1 个初判请求不同，差在一个判不动的候选上）。第二段的期望值也都从同一次运行的基线推。各遍的线上数据目录
不同，新笔记章节的 `section_id` 也不同（它对解析时的临时路径算哈希），所以比提案时去掉 `section_id`
（`normalized_proposal`）。

“提案相同”的比法：提案和条目读出来（`store.load_relation_proposal`），去掉三个时间和各节的 `section_id`，提案号、
任务号换成占位符，操作编号（`op_` + 12 位，由提案号推出来，也出现在补丁的标记里）按出现的先后换成 `<op1>`、`<op2>`…，
剩下的（关系、两节的位置和正文、理由、证据、补丁、去重指纹）逐项相同。

只打印计数、耗时和哈希摘要，不打印笔记内容。退出码：0 全部核对通过；1 有核对没通过（逐条打印）；2 拒绝运行
（`--work` 不是新的空目录、预热失败等）。
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from types import ModuleType
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings  # noqa: E402
from app.contracts.writeback import AnalysisJob, AnalysisJobStatus, RelationProposal  # noqa: E402
from app.indexing.store import connect_sqlite  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.snapshot import CachedEmbedder, EmbedCache, load_embedding_config, sync_index  # noqa: E402
from app.writeback.analyze import (  # noqa: E402
    EMBED_CACHE_FILENAME,
    INDEX_DB_FILENAME,
    LEDGER_FILENAME,
    RUNS_DIRNAME,
    TRAJECTORIES_FILENAME,
    live_exclude_dirs,
)
from app.writeback.jobs import AnalysisJobRunner, git_code_version, load_job  # noqa: E402
from app.writeback.store import load_relation_proposal  # noqa: E402


def _load_sibling(file_name: str, module_name: str) -> ModuleType:
    """按文件路径加载同目录的另一个脚本（`eval/` 不是包），写法同 `latency_batch._sibling`。"""
    path = Path(__file__).resolve().parent / file_name
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


fake = _load_sibling("fake_model_server.py", "e4b2_fake_model_server")

CHAT_MODEL = "fake-chat"
EMBED_MODEL = "fake-embed"
WARMUP_RUN_ID = "_warmup"
PRODUCT_DB_FILENAME = "product.sqlite3"
SERVER_LOG_FILENAME = "server.jsonl"
SEED_DIRNAME = "seed"
CHILD_TIMEOUT_SECONDS = 600
JOB_TIMEOUT_SECONDS = 300
POLL_SECONDS = 0.1
RUNNER_STOP_SECONDS = 5.0
# 子进程从父进程继承的环境变量（其余一概不带，免得带进真实的服务地址和密钥）。
INHERITED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SYSTEMROOT")

ROLE_WARMUP = "warmup"
ROLE_ANALYZE = "analyze"

# 账本行 / 假服务请求的种类（和 `fake_model_server` 的 kind 同名）。
KIND_JUDGE = fake.KIND_JUDGE
KIND_VERIFY = fake.KIND_VERIFY
KIND_LINK_SELECT = fake.KIND_LINK_SELECT
CHAT_KINDS = (KIND_JUDGE, KIND_VERIFY, KIND_LINK_SELECT)
KIND_LABELS = {KIND_JUDGE: "初判", KIND_VERIFY: "查证", KIND_LINK_SELECT: "互链取舍"}
# E4a：命中判断缓存的账本行带这个标记，不是真的发出去的请求。
CACHE_HIT_FLAG = "cache_hit"


class Refused(Exception):
    """拒绝运行（退出码 2）。消息里没有笔记内容。"""


# ---------------------------------------------------------------- 编造的小库

NEW_NOTE = "收件箱/菜园周会纪要.md"
COMPOST_NOTE = "菜园/堆肥手册.md"
GIT_IDENTITY = ("-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false")
FIRST_COMMIT_DATE = "2026-03-01T08:00:00+00:00"
SECOND_COMMIT_DATE = "2026-04-15T08:00:00+00:00"
# 线上给模型看的“入库时间”取文件的修改时间（Linux 没有创建时间），所以每个 .md 的修改时间都设成固定值。
OLD_NOTE_MTIME = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc).timestamp()
NEW_NOTE_MTIME = datetime(2026, 6, 10, 8, 0, tzinfo=timezone.utc).timestamp()

# 堆肥配方：旧笔记当前这一版是 A1–A10；第一次提交时只有 A1–A6（所以查证的 section_history 有一个更早的版本）；
# 新笔记这一节是 A1–A9 加一句不同的结尾：大段重合 → 判合并 → 送去查证。
_A = (
    "菜园的堆肥按体积配比，绿料和褐料大约一比二，绿料是菜叶和咖啡渣，褐料是落叶和碎纸板。",
    "厨余只收生的蔬果皮，熟食、肉骨和油水一律不进堆，免得招来老鼠和苍蝇。",
    "每加一层二十厘米厚的绿料，就盖一层十厘米厚的褐料，最上面一层一定是褐料。",
    "湿度以手捏成团、松手就散为准，太干就洒淘米水，太湿就多掺一些碎纸板。",
    "新堆三天内中心温度会升到五十度以上，用长柄温度计插到堆心去量。",
    "温度连续一周低于三十度，说明氮不够，可以补一桶新鲜的草屑再翻匀。",
    "堆肥箱放在背阴的地方，底部垫一层粗树枝，让空气能从下面钻进去。",
    "成熟的堆肥颜色发黑、闻起来像雨后的泥土，一般需要两到三个月。",
    "出料前先过一遍一厘米孔的筛子，筛下来的粗块倒回新堆当引子。",
    "筛好的堆肥装进编织袋，放在工具棚里，春播前统一分给各块地。",
)
_A_NEW_ENDING = "筛好的堆肥先摊开晾两天，再按各块地的面积分装，周会上登记领取。"
_T = (
    "夏天每周翻一次堆，冬天两周翻一次，雨季翻堆之前要先把防雨布盖好。",
    "翻堆时把外圈的料翻到中间，中间的料翻到外圈，让每一部分都发热。",
    "翻堆用的叉子挂在堆肥箱旁边的挂钩上，用完要冲掉泥再挂回去。",
    "如果翻开后闻到酸臭味，说明太湿又不透气，要加干料并且多翻一次。",
    "看到大量白色菌丝是正常现象，说明分解正在进行，不需要特别处理。",
    "每次翻堆后在记录本上写下日期、温度和加了什么料，方便以后对照。",
    "翻堆的人轮流担任，名单排在记录本的最后一页，换人要提前说一声。",
)
# 浇水排班：新旧两节共用 7 句，各有 4 句自己的：相关但各有内容 → 判互链；重合得多 → 取舍时留下。
_B_SHARED = (
    "浇水按地块分组，每组两户，一周轮换一次，周一早上在群里交接钥匙。",
    "夏季每天早上七点前浇一遍，傍晚再看一次土的干湿，干了才补水。",
    "水龙头在东门边上，用完要把水管盘好挂起来，不要拖在地上。",
    "每块地浇水的量以土湿到一指深为准，不要浇到地面积水。",
    "幼苗期用花洒细细地浇，不要拿水管直冲，免得把土和种子冲走。",
    "轮到的人如果出差，要自己找人换班，并且在排班表上改好名字。",
    "冬天水管容易冻住，早上浇水前先放一会儿水，听到水声顺了再用。",
)
_B_OLD = (
    "去年夏天有两周没人浇水，西边三块地的辣椒全晒蔫了，后来才定下排班。",
    "排班表最早贴在工具棚门上，被雨淋花了好几次，后来改成在群里发。",
    "那时候每块地各浇各的，水费也按户平摊，账一直算不清楚。",
    "第一版排班只排了工作日，周末常常没人管，第二个月补上了周末。",
)
_B_NEW = (
    "这周开始把排班表改成两周一张，节假日那几天单独再排一次。",
    "新来的三户先跟着老住户浇一轮，熟悉了水阀和水管的位置再单独排。",
    "周会决定在水龙头旁边装一个计时器，每组每次用水不超过二十分钟。",
    "排班表的电子版放在群公告里，谁换了班直接在公告下面留言。",
)
_R = (
    "下大雨之前把育苗盘搬进棚里，露天的苗床盖上旧窗纱，防止被雨砸坏。",
    "雨后先看排水沟有没有堵住，落叶和泥块要及时清出来。",
    "低洼的两块地雨后容易积水，要在地头挖一道浅沟把水引走。",
    "连阴天不要追肥，肥料会被雨水冲走，还容易烧根。",
    "雨停后土太黏的时候不要下地踩，等表面发白了再进去干活。",
    "被风吹倒的竹架要在第二天扶起来，绑绳也换成新的。",
    "台风预报发布以后，值班的人负责检查棚顶的压石和门锁。",
)
# 番茄病害：同浇水排班的设计（共用 7 句，各 4 句）。
_C_SHARED = (
    "番茄下部的叶子先出现褐色小斑点，斑点周围有一圈黄晕，慢慢往上蔓延。",
    "发病的叶子要摘下来装袋带走，不能扔进堆肥箱，免得病菌过冬。",
    "浇水时只浇根部，不要把水溅到叶子上，叶面潮湿的时候病斑长得最快。",
    "植株之间留出一拃宽的空隙，打掉贴地的老叶，让下面通风。",
    "连着下雨的那几天最容易发病，雨停后的第一天就要巡查一遍。",
    "同一块地明年不再种番茄和茄子，换成豆类或者叶菜轮作。",
    "摘叶用的剪刀每剪完一株就用酒精棉擦一遍，不要把病菌带到下一株。",
)
_C_OLD = (
    "最早发现叶斑的是南边第二块地，当时以为是缺肥，追了两次肥也没有好。",
    "后来对照图鉴，确认是早疫病，和去年在辣椒上看到的不是一回事。",
    "有人提议喷药，但菜园约定过不用化学农药，所以只用摘叶和通风的办法。",
    "病得最重的两株最后整株拔掉了，根部的土也挖出来晒了三天。",
)
_C_NEW = (
    "周会上统计，这一季有五块地的番茄出现了叶斑，其中两块比较严重。",
    "大家同意下周六集中处理一次，每块地的主人自己摘叶，统一装袋运走。",
    "下一季的番茄苗改买抗病的品种，种苗钱从公共经费里出一半。",
    "巡查的结果写在群里的表格上，哪一块地哪天看过、看到什么都记下来。",
)
_P = (
    "蚜虫多出现在嫩梢和叶背，是成片的绿色小虫，叶子会被吸得卷起来。",
    "发现得早可以用手指捏掉，或者用水管的细水流把它们冲下去。",
    "用一勺洗洁精兑一升水喷在叶背上，隔三天再喷一次。",
    "在菜地边种几棵万寿菊和薄荷，可以引来瓢虫，瓢虫专吃蚜虫。",
    "蚂蚁会保护蚜虫，看到蚂蚁成队上下，就要检查附近的叶子。",
    "黄色粘虫板挂在离植株一尺高的地方，两周换一次。",
    "不要为了蚜虫去喷化学农药，那样会把瓢虫和蜜蜂一起杀掉。",
)
# 工具借用：新旧两节只共用 4 句、各有 7 句自己的：仍判互链，但重合得少 → 取舍时不留。
_D_SHARED = (
    "工具棚的钥匙放在东门的密码盒里，密码每个月第一天在群里更新。",
    "借工具要在门后的登记本上写名字和时间，还的时候在后面打勾。",
    "锄头、铁锹和耙子当天借当天还，不能带回家过夜。",
    "借出去的工具如果找不到了，要在登记本上写明最后一次在哪里用过。",
)
_D_OLD = (
    "电动修枝剪只有两把，要提前一天在群里说，用完把电池放回充电座。",
    "手推车的轮胎容易漏气，借之前先捏一下，没气了就用棚里的打气筒。",
    "工具上沾的泥要在水池边刷干净，晾干以后再挂回墙上原来的位置。",
    "弄坏工具不用赔，但要在登记本上写清楚坏在哪里，方便统一修。",
    "梯子只能两个人一起用，一个人爬、一个人扶，小孩不能碰。",
    "棚里的灯开关在门内侧，最后一个离开的人负责关灯锁门。",
    "借用规则是前年秋天定下的，当时工具总是找不到，大家商量后才有了登记本。",
)
_D_NEW = (
    "周会上说最近有三次工具晚还，影响了第二天别人用，大家要注意。",
    "有人建议在棚里装个小白板，写上当前谁借走了什么，一眼就能看到。",
    "新买的两把小铲子放在左边架子的最下层，给带孩子来的家庭用。",
    "下个月开始试行押金，借电动工具先交二十元，还回来就退。",
    "以后每季度清点一次工具，缺了什么列一张单子交给会计统一买。",
    "钥匙密码不要发到别的群里，外人来帮忙要有人陪着进棚。",
    "登记本快写满了，下周会计顺路买一本新的，旧的留在棚里备查。",
)
_M = (
    "修枝剪每用三次就要擦一遍刀口，滴两滴缝纫机油再合上。",
    "铁锹的刃口每季度磨一次，用平锉从里往外推，不要来回拉。",
    "木柄出现裂纹先用砂纸打平，再缠一圈布胶带，裂得厉害就换新柄。",
    "水管冬天要排空收进棚里，冻裂过一次之后，接头都换成了铜的。",
    "打气筒的气嘴很容易丢，用细绳拴在筒身上。",
    "割草机的刀片每年开春拆下来磨，磨完要做平衡，不然震得手麻。",
    "保养用的油、锉刀和砂纸放在右边的铁皮箱里，用完记得盖好。",
)
# 周末活动、预算说明：只在新笔记里，和库里哪一节都不相干 → 判不动。
_E = (
    "下周六上午九点在菜园门口集合，先做半小时的公共区域除草。",
    "十点以后是亲子种植时间，每个孩子领一个小花盆，种一棵香草带回家。",
    "中午在凉亭里一起吃饭，每家带一个菜，饮用水由组织的人准备。",
    "下午请了附近花店的店主来讲怎么给盆栽换土，大约一个小时。",
    "活动当天的照片统一发到群相册里，不要在公开的平台上发孩子的正脸。",
    "报名截止到本周四晚上，人数超过三十人就分成上午、下午两批。",
    "如果当天下雨，活动推迟一周，提前一晚在群里通知。",
    "活动结束后每户认领一段围栏，把松掉的铁丝重新拧紧。",
    "需要两位志愿者提前一小时到场，摆桌子、烧开水、贴指路的牌子。",
    "活动的花费从公共经费里出，每户不另外收钱。",
    "结束前大家一起合影，再把凉亭和门口的垃圾收拾干净，下午五点前散场。",
)
_F = (
    "这一季的公共经费还剩一千二百元，主要来自年初每户交的一百元。",
    "已经花掉的部分包括买种苗四百元、修水管一百五十元和买筛子八十元。",
    "下一季计划买一个新的堆肥箱，询价下来大约三百元，等秋天打折再买。",
    "每笔支出都要有小票，拍照发到群里，由会计每个月汇总一次。",
    "超过两百元的支出要在周会上举手表决，过半数同意才能买。",
    "年底如果有结余，转入下一年，不退给各户。",
    "会计的任期是一年，明年三月改选，有意向的人可以先跟着记账。",
    "账本放在共享文件夹里，任何一户都可以随时查看。",
)
# 不相干的旧笔记（各一节），给召回凑候选。
_UNRELATED: dict[str, tuple[str, tuple[str, ...]]] = {
    "生活/咖啡烘焙.md": ("烘焙曲线", (
        "生豆先在八十度预热两分钟，入豆以后把火力开到最大。",
        "一爆大约在第九分钟出现，听到密集的噼啪声就把火力降一半。",
        "浅烘在一爆结束后一分钟出锅，中烘再多等一分半钟。",
        "出锅后马上倒进冷却盘，用风扇吹三分钟，不然余温会继续烘。",
        "每一锅都记下入豆温度、一爆时间和出锅温度，方便下次调整。",
        "烘好的豆子要养三天再磨，刚烘完的二氧化碳太多，萃取不稳定。",
        "同一款豆子试过三种曲线，最后觉得中烘的甜感最好。",
    )),
    "生活/跑步训练.md": ("间歇跑", (
        "间歇跑安排在周二晚上，先慢跑两公里热身，再做动态拉伸。",
        "主课是八组四百米，每组的配速比比赛配速快十五秒。",
        "组间慢走九十秒，心率降到一百二十以下再开始下一组。",
        "最后两组如果配速掉得厉害，宁可少跑一组也不要硬撑。",
        "结束后慢跑一公里放松，回家用泡沫轴滚一遍大腿和小腿。",
        "间歇跑的第二天只安排轻松跑或者休息，不叠加高强度。",
        "每四周测一次一公里的成绩，看看配速有没有进步。",
    )),
    "读书/读书会记录.md": ("第三次讨论", (
        "这次讨论的是那本关于城市街道的书，一共来了八个人。",
        "大家对书里说的街道眼睛这个说法印象最深，觉得和小区的情况很像。",
        "有人不同意作者对高楼的看法，认为现在的高层也能有热闹的底商。",
        "讨论到一半跑题去聊了附近的菜市场改造，聊了快二十分钟。",
        "主持人提醒下次每人准备一个书里的段落，带着问题来。",
        "下一本书投票选了讲食物运输的那本，下个月第二个周日讨论。",
        "会后整理了一份摘录，放在共享文件夹里，大家可以补充。",
    )),
    "生活/旅行计划.md": ("行程", (
        "第一天坐早班高铁到古镇，中午前放下行李，下午沿着河走一圈。",
        "第二天早上去看早市，然后坐公交去山脚，爬到半山的寺庙。",
        "第三天留给博物馆和老街，晚上坐夜车回来，第二天正常上班。",
        "住宿订在离车站步行十分钟的民宿，带一个小院子。",
        "预算控制在每人一千五百元以内，门票和车票提前在网上买好。",
        "如果第二天下雨，爬山改成去看皮影戏和逛书店。",
        "出发前一天检查身份证、充电宝和雨伞，药品带一小包。",
    )),
    "工作/上线复盘.md": ("上线问题", (
        "这次上线前没有做数据库迁移的演练，导致切换时停了二十分钟。",
        "监控告警发到了一个没人看的群，值班的人半小时后才发现。",
        "回滚脚本写好了但是没在测试环境跑过，第一次执行就报错。",
        "复盘决定以后每次上线前一天做一次完整的演练，并记录耗时。",
        "告警统一发到值班手机上，值班表每周一在群里确认一次。",
        "回滚脚本和上线脚本放在同一个仓库，评审的时候一起看。",
        "下次复盘在一个月以后，看这些改进有没有落实。",
    )),
    "生活/家常菜.md": ("红烧茄子", (
        "茄子切滚刀块，撒一点盐腌十分钟，挤掉水分再下锅。",
        "锅里油多放一些，茄子炸到表面金黄就捞出来控油。",
        "留底油爆香葱姜蒜，加一勺豆瓣酱炒出红油。",
        "茄子回锅，加生抽、老抽和一点糖，再加小半碗水。",
        "小火焖三分钟，最后用水淀粉勾薄芡，撒上葱花出锅。",
        "想少油的话可以先把茄子蒸熟，再下锅烧，味道差一点但不腻。",
        "配米饭最好，剩下的第二天拌面也好吃。",
    )),
    "学习/摄影入门.md": ("曝光三要素", (
        "光圈决定进光量和景深，数字越小光圈越大，背景越虚。",
        "快门速度决定画面是凝固还是拖影，拍跑动的孩子至少五百分之一秒。",
        "感光度越高画面越亮，但噪点也越多，白天尽量用一百到四百。",
        "三个参数互相牵制，调大一个就要相应调小另一个，曝光才不变。",
        "刚开始可以用光圈优先模式，只管光圈，快门让相机自己算。",
        "逆光拍人像时对着脸测光，或者加一档曝光补偿。",
        "每次出去拍完挑十张，对照参数看看哪里可以改进。",
    )),
    "学习/吉他练习.md": ("和弦转换", (
        "每天先花五分钟爬格子热手，从一品到五品，上下各一遍。",
        "今天练的是C和弦到G和弦的转换，节拍器设在六十。",
        "左手手指要提前准备，换和弦时无名指先动，其他手指跟上。",
        "每个和弦扫四下，连续换十次不出杂音才把速度加五。",
        "按弦的手指要立起来，指尖用力，不要碰到旁边的弦。",
        "练完录一小段，听听哪里断了，第二天重点练那一处。",
        "一周后把速度提到八十，再加上F和弦的横按。",
    )),
    "生活/搬家清单.md": ("打包顺序", (
        "提前两周开始打包，先装书和换季的衣服，这些平时用不到。",
        "每个箱子贴上房间名字和编号，再在本子上记下箱子里有什么。",
        "碗碟用旧报纸一个一个包好，竖着放，箱子底部垫毛巾。",
        "最后三天打包厨房和卫生间，留下必需的几样放进随身箱。",
        "电器的说明书和螺丝装进同一个密封袋，贴在电器背面。",
        "搬家当天早上拆床和桌子，零件分别装袋，写上是哪件家具的。",
        "新家先打扫再搬进去，大件家具按画好的位置一次放到位。",
    )),
}


def _section(heading: str, sentences: Sequence[str]) -> str:
    return f"## {heading}\n\n{''.join(sentences)}\n"


def _note(*sections: str) -> str:
    return "\n".join(sections)


def old_notes(*, first_commit: bool = False) -> dict[str, str]:
    """旧笔记：库内路径 → 全文。`first_commit=True` 时堆肥手册是第一次提交时的样子（配方只有前 6 句）。"""
    compost = _A[:6] if first_commit else _A
    notes = {
        COMPOST_NOTE: _note(_section("堆肥配方", compost), _section("翻堆频率", _T)),
        "菜园/浇水记录.md": _note(_section("浇水排班", _B_SHARED + _B_OLD), _section("雨天处理", _R)),
        "菜园/病虫害观察.md": _note(_section("番茄叶斑", _C_SHARED + _C_OLD), _section("蚜虫", _P)),
        "菜园/工具清单.md": _note(_section("借用规则", _D_SHARED + _D_OLD), _section("工具保养", _M)),
    }
    for path, (heading, sentences) in _UNRELATED.items():
        notes[path] = _section(heading, sentences)
    return notes


def new_note_text() -> str:
    """新笔记：6 节，依次设计成合并、互链（留）、互链（留）、互链（不留）、不动、不动。"""
    return _note(
        _section("堆肥配方", _A[:9] + (_A_NEW_ENDING,)),
        _section("浇水排班", _B_SHARED + _B_NEW),
        _section("番茄病害", _C_SHARED + _C_NEW),
        _section("工具借用", _D_SHARED + _D_NEW),
        _section("周末活动", _E),
        _section("预算说明", _F),
    )


def _vault_git(vault: Path, *args: str, date: str | None = None) -> None:
    """在小库里跑 git：只用自带的身份，不读系统和用户的 git 配置；`date` 同时设成作者和提交时间。"""
    env = {key: os.environ[key] for key in INHERITED_ENV if key in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if date is not None:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    subprocess.run(
        ["git", "-C", str(vault), *GIT_IDENTITY, *args], env=env, capture_output=True, text=True, check=True
    )


def _write(vault: Path, rel: str, text: str) -> None:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_vault(vault: Path) -> None:
    """生成小库（只有旧笔记）：两次提交（日期固定），然后把每个 .md 的修改时间设成固定值。`vault` 不能已存在。"""
    vault.mkdir(parents=True)
    _vault_git(vault, "-c", "init.defaultBranch=main", "init", "-q")
    for rel, text in old_notes(first_commit=True).items():
        _write(vault, rel, text)
    _vault_git(vault, "add", "-A")
    _vault_git(vault, "commit", "-q", "-m", "旧笔记", date=FIRST_COMMIT_DATE)
    _write(vault, COMPOST_NOTE, old_notes()[COMPOST_NOTE])
    _vault_git(vault, "commit", "-q", "-a", "-m", "补全堆肥配方", date=SECOND_COMMIT_DATE)
    for rel in old_notes():
        os.utime(vault / rel, (OLD_NOTE_MTIME, OLD_NOTE_MTIME))


def write_new_note(vault: Path) -> None:
    """把新笔记写进库里（不进 git：刚写好、还没提交），修改时间设成固定值。"""
    _write(vault, NEW_NOTE, new_note_text())
    os.utime(vault / NEW_NOTE, (NEW_NOTE_MTIME, NEW_NOTE_MTIME))


# ---------------------------------------------------------------- 目录、子进程


@dataclass(frozen=True)
class PassPaths:
    """一遍（或 seed）的目录：库、线上数据目录、产品库、假服务的请求记录。"""

    root: Path

    @property
    def vault(self) -> Path:
        return self.root / "vault"

    @property
    def live(self) -> Path:
        return self.root / "live"

    @property
    def product_db(self) -> Path:
        return self.root / PRODUCT_DB_FILENAME

    @property
    def server_log(self) -> Path:
        return self.root / SERVER_LOG_FILENAME

    def child_log(self, role: str) -> Path:
        return self.root / f"child-{role}.log"

    def ledger_path(self, job_id: str) -> Path:
        return self.live / RUNS_DIRNAME / job_id / LEDGER_FILENAME

    def trajectories_path(self, job_id: str) -> Path:
        return self.live / RUNS_DIRNAME / job_id / TRAJECTORIES_FILENAME


def prepare_work_dir(raw: Path) -> Path:
    work = Path(raw).expanduser()
    if work.exists() and (not work.is_dir() or any(work.iterdir())):
        raise Refused(f"--work 要是一个新的或空的目录：{work}")
    work.mkdir(parents=True, exist_ok=True)
    return work.resolve()


def child_env(paths: PassPaths, base_url: str) -> dict[str, str]:
    """子进程的环境变量：从头组，只继承 `INHERITED_ENV`；对话和向量都指到假服务，三个目录指到这一遍的目录。"""
    env = {key: os.environ[key] for key in INHERITED_ENV if key in os.environ}
    env.update(
        {
            "PYTHONPATH": str(BACKEND_DIR),
            "KS_VAULT_DIR": str(paths.vault),
            "KS_RELATION_LIVE_DIR": str(paths.live),
            "KS_INDEX_DB_PATH": str(paths.product_db),
            # 分析期间会临时指到线上数据目录；这里先指到这一遍自己的目录，万一有东西绕开也不会落进 data/private。
            "KS_REPLAY_DIR": str(paths.root / "replay-guard"),
            "KS_RELATION_PROVIDER": "fake",
            "KS_RELATION_BASE_URL": base_url,
            "KS_RELATION_API_KEY": "fake-key",
            "KS_RELATION_MODEL": CHAT_MODEL,
            "KS_RELATION_EMBED_PROVIDER": "fake",
            "KS_RELATION_EMBED_BASE_URL": base_url,
            "KS_RELATION_EMBED_API_KEY": "fake-key",
            "KS_RELATION_EMBED_MODEL": EMBED_MODEL,
            "KS_RELATION_JUDGE_CONCURRENCY": "1",
            "KS_RELATION_JUDGE_CACHE": "on",
        }
    )
    return env


@dataclass(frozen=True)
class ChildOutcome:
    returncode: int
    report: dict[str, Any]  # 子进程 stdout 最后一行的 JSON（没有时为空）
    seconds: float


def run_child(paths: PassPaths, base_url: str, role: str, *extra: str) -> ChildOutcome:
    """起一个子进程跑 `_child <role>`，等它结束。stderr 写进这一遍目录里的 `child-<role>.log`。
    第二段的注入在 `extra` 里传打断点（子进程在导入后端代码之后、提交任务之前把函数包一层）。"""
    command = [sys.executable, str(Path(__file__).resolve()), "_child", role, *extra]
    started = time.monotonic()
    with paths.child_log(role).open("w", encoding="utf-8") as stderr:
        try:
            completed = subprocess.run(
                command,
                env=child_env(paths, base_url),
                cwd=paths.root,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                timeout=CHILD_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ChildOutcome(returncode=-1, report={"error": "timeout"}, seconds=time.monotonic() - started)
    report: dict[str, Any] = {}
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    if lines:
        try:
            parsed = json.loads(lines[-1])
            report = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            report = {}
    return ChildOutcome(returncode=completed.returncode, report=report, seconds=time.monotonic() - started)


def prepare_seed(work: Path) -> PassPaths:
    """建 `<work>/seed`：小库（只有旧笔记）→ 子进程同步索引和向量缓存（向量指到假服务）→ 写进新笔记。"""
    seed = PassPaths(work / SEED_DIRNAME)
    seed.root.mkdir(parents=True)
    build_vault(seed.vault)
    with fake.FakeModelServer(seed.server_log) as server:
        outcome = run_child(seed, server.base_url, ROLE_WARMUP)
    if outcome.returncode != 0:
        raise Refused(f"预热（同步索引）失败，退出码 {outcome.returncode}；看 {seed.child_log(ROLE_WARMUP)}")
    write_new_note(seed.vault)
    return seed


def open_pass(seed: PassPaths, root: Path) -> PassPaths:
    """新的一遍：把 seed 的库（含 .git）和线上数据目录整个复制到 `root` 下（保留修改时间）；产品库是新的。"""
    paths = PassPaths(root)
    root.mkdir(parents=True)
    shutil.copytree(seed.vault, paths.vault, symlinks=True)
    shutil.copytree(seed.live, paths.live, symlinks=True)
    return paths


# ---------------------------------------------------------------- 读结果


def read_job(product_db: Path, job_id: str) -> AnalysisJob | None:
    if not product_db.exists():
        return None
    connection = connect_sqlite(product_db)
    try:
        return load_job(connection, job_id)
    finally:
        connection.close()


def read_proposal(product_db: Path, proposal_id: str) -> RelationProposal | None:
    connection = connect_sqlite(product_db)
    try:
        return load_relation_proposal(connection, proposal_id)
    finally:
        connection.close()


def sent_rows(records: Sequence[Any]) -> list[Any]:
    """账本里真的发出去的行：去掉命中判断缓存的（E4a 起带 `cache_hit` 标记；之前没有这样的行）。"""
    return [record for record in records if CACHE_HIT_FLAG not in (record.flags or [])]


def ledger_kind(record: Any) -> str:
    """对话账本行 → 初判 / 查证 / 互链取舍（取舍的行 `system` 也是 B，靠提示词版本认）。"""
    if (record.prompt_version or "").startswith("link_select"):
        return KIND_LINK_SELECT
    if record.system == "C":
        return KIND_VERIFY
    if record.system in ("B", "Bplus"):
        return KIND_JUDGE
    return "other"


_OP_ID_RE = re.compile(r"op_[0-9a-f]{12}")
_PROPOSAL_TIMES = ("created_at", "decided_at", "finished_at")


def normalized_proposal(proposal: RelationProposal, job_id: str) -> dict[str, Any]:
    """去掉随任务变的部分之后的提案（比法见模块说明）。"""
    data = proposal.model_dump(mode="json")
    for key in _PROPOSAL_TIMES:
        data.pop(key, None)
    for item in data.get("items", []):
        for side in ("new_section", "old_section"):
            if isinstance(item.get(side), dict):
                item[side].pop("section_id", None)
    text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    text = text.replace(proposal.proposal_id, "<proposal>").replace(job_id, "<job>")
    op_names: dict[str, str] = {}
    text = _OP_ID_RE.sub(lambda match: op_names.setdefault(match.group(0), f"<op{len(op_names) + 1}>"), text)
    return json.loads(text)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def request_sequence(events: Sequence[Mapping[str, Any]]) -> list[str]:
    """假服务收到的请求，按到达的先后：`接口:请求体的 sha256`。"""
    return [f"{event['endpoint']}:{event['sha256']}" for event in fake.received(list(events))]


def unanswered(events: Sequence[Mapping[str, Any]]) -> int:
    """收到了、但没有以 200 回复完的请求数。"""
    replied = {event["seq"] for event in events if event.get("event") == fake.EVENT_REPLIED and event.get("status") == 200}
    return sum(1 for event in fake.received(list(events)) if event["seq"] not in replied)


def verify_steps(path: Path) -> list[int]:
    """查证轨迹里每一对走的步数。"""
    if not path.exists():
        return []
    steps = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            steps.append(len(json.loads(line).get("steps") or []))
    return steps


@dataclass
class PassResult:
    """一遍不出故障的分析的结果（只有计数、哈希和规范化后的提案，不含笔记内容）。"""

    name: str
    seconds: float
    job_id: str | None = None
    status: str | None = None
    error_code: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    items: Counter[str] = field(default_factory=Counter)
    ledger_chat: Counter[str] = field(default_factory=Counter)
    server_chat: Counter[str] = field(default_factory=Counter)
    ledger_embed: int = 0
    server_embed: int = 0
    unanswered: int = 0
    verify_steps: list[int] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)
    proposal: dict[str, Any] | None = None
    problems: list[str] = field(default_factory=list)


def summarize_pass(name: str, paths: PassPaths, outcome: ChildOutcome) -> PassResult:
    """读这一遍的任务、提案、账本、轨迹和假服务的请求记录，做基线的几条核对（问题记进 `problems`）。"""
    result = PassResult(name=name, seconds=outcome.seconds)
    job_id = outcome.report.get("job_id")
    if outcome.returncode != 0 or not isinstance(job_id, str):
        result.problems.append(f"{name}：分析子进程退出码 {outcome.returncode}（看 {paths.child_log(ROLE_ANALYZE)}）")
    events = fake.read_log(paths.server_log)
    result.requests = request_sequence(events)
    result.unanswered = unanswered(events)
    for event in fake.received(events):
        if event["endpoint"] == fake.ENDPOINT_CHAT:
            result.server_chat[event["kind"]] += 1
        elif event["endpoint"] == fake.ENDPOINT_EMBEDDINGS:
            result.server_embed += 1
    if not isinstance(job_id, str):
        return result

    result.job_id = job_id
    job = read_job(paths.product_db, job_id)
    if job is None:
        result.problems.append(f"{name}：产品库里没有这个任务")
        return result
    result.status, result.error_code, result.counts = job.status.value, job.error_code, dict(job.counts)
    records = sent_rows(Ledger(paths.ledger_path(job_id)).records())
    for record in records:
        if record.kind == "chat":
            result.ledger_chat[ledger_kind(record)] += 1
        else:
            result.ledger_embed += 1
    result.verify_steps = verify_steps(paths.trajectories_path(job_id))
    if job.proposal_id:
        proposal = read_proposal(paths.product_db, job.proposal_id)
        if proposal is not None:
            result.proposal = normalized_proposal(proposal, job_id)
            result.items = Counter(item.relation.value for item in proposal.items)

    if job.status != AnalysisJobStatus.DONE:
        result.problems.append(f"{name}：任务没有做完（{job.status.value} {job.error_code or ''}）".rstrip())
    if result.proposal is None:
        result.problems.append(f"{name}：没有出提案")
    if result.server_chat != result.ledger_chat or result.server_embed != result.ledger_embed:
        result.problems.append(f"{name}：假服务收到的请求数和账本里真的发出去的行数不相等")
    if result.unanswered:
        result.problems.append(f"{name}：有 {result.unanswered} 个请求没有以 200 回复完")
    if result.ledger_chat[KIND_JUDGE] < 1:
        result.problems.append(f"{name}：没有初判的调用")
    if not any(steps >= 2 for steps in result.verify_steps):
        result.problems.append(f"{name}：没有一对被送去查证并走了两步以上")
    if result.counts.get("links_select_input", 0) < 1 or result.ledger_chat[KIND_LINK_SELECT] < 1:
        result.problems.append(f"{name}：没有互链被送去取舍")
    return result


def run_pass(seed: PassPaths, root: Path, name: str) -> PassResult:
    """不出故障地分析一遍：全新的目录、新的假服务、一个分析子进程。"""
    paths = open_pass(seed, root)
    with fake.FakeModelServer(paths.server_log) as server:
        outcome = run_child(paths, server.base_url, ROLE_ANALYZE)
    return summarize_pass(name, paths, outcome)


# ---------------------------------------------------------------- baseline


def _kinds_text(counter: Mapping[str, int]) -> str:
    return "、".join(f"{KIND_LABELS[kind]} {counter.get(kind, 0)}" for kind in CHAT_KINDS)


def _print_pass(index: int, result: PassResult) -> None:
    items = "、".join(f"{relation} {count}" for relation, count in sorted(result.items.items())) or "无"
    proposal = f"提案 1 份（条目 {sum(result.items.values())} 个：{items}）" if result.proposal is not None else "没有提案"
    print(f"第 {index} 遍（{result.name}）：任务 {result.status or '没有'}，用时 {result.seconds:.1f} 秒；{proposal}")
    chat_total = sum(result.ledger_chat.values())
    print(
        f"  对话调用（账本里真的发出去的）{chat_total} 次：{_kinds_text(result.ledger_chat)}；"
        f"向量调用 {result.ledger_embed} 次"
    )
    equal = result.server_chat == result.ledger_chat and result.server_embed == result.ledger_embed
    print(
        f"  假服务收到：对话 {sum(result.server_chat.values())} 次（{_kinds_text(result.server_chat)}），"
        f"向量 {result.server_embed} 次；和账本相等：{'是' if equal else '否'}；没回复完的 {result.unanswered} 个"
    )
    counts = result.counts
    print(
        f"  判断 {counts.get('sections_judged', 0)} 节、候选对 {counts.get('candidate_pairs', 0)} 个；"
        f"查证：送去 {counts.get('pairs_escalated', 0)} 对、交了结果 {counts.get('verify_delivered', 0)} 对、"
        f"每对的步数 {result.verify_steps or '无'}；"
        f"互链取舍：送去 {counts.get('links_select_input', 0)} 条、没留 {counts.get('links_not_selected', 0)} 条"
    )
    proposal_digest = digest(result.proposal)[:16] if result.proposal is not None else "无"
    print(
        f"  请求哈希序列：{len(result.requests)} 个请求，摘要 {digest(result.requests)[:16]}；"
        f"提案（规范化后）摘要 {proposal_digest}"
    )


def git_worktree_dirty(root: Path) -> bool | None:
    """工作区有没有未提交的改动（同 `link_select_check.git_worktree_dirty`）；拿不到时为 None。"""
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return bool(completed.stdout.strip())


def cmd_baseline(args: argparse.Namespace) -> int:
    if args.passes < 1:
        raise Refused("--passes 至少是 1")
    started = time.monotonic()
    work = prepare_work_dir(args.work)
    print(f"工作目录：{work}", flush=True)
    seed = prepare_seed(work)
    seed_seconds = time.monotonic() - started
    print(f"准备小库和预热（同步索引）用时 {seed_seconds:.1f} 秒", flush=True)

    results = [run_pass(seed, work / f"baseline-{index}", f"baseline-{index}") for index in range(1, args.passes + 1)]
    for index, result in enumerate(results, start=1):
        _print_pass(index, result)

    problems = [problem for result in results for problem in result.problems]
    if len(results) > 1:
        first = results[0]
        same_requests = all(result.requests == first.requests for result in results[1:])
        same_proposal = all(result.proposal == first.proposal for result in results[1:])
        print(
            f"{len(results)} 遍对比：请求哈希序列{'相同' if same_requests else '不同'}；"
            f"提案（规范化后）{'相同' if same_proposal else '不同'}"
        )
        if not same_requests:
            problems.append("各遍的请求哈希序列不同")
        if not same_proposal:
            problems.append("各遍的提案（规范化后）不同")
    dirty = git_worktree_dirty(ROOT_DIR)
    dirty_text = {True: "工作区有未提交的改动", False: "工作区干净", None: "拿不到工作区状态"}[dirty]
    print(f"代码版本：{git_code_version(ROOT_DIR) or '拿不到'}（{dirty_text}）")
    print(f"总用时 {time.monotonic() - started:.1f} 秒（其中准备小库和预热 {seed_seconds:.1f} 秒）")
    if problems:
        print("结果：不通过")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("结果：通过")
    return 0


# ---------------------------------------------------------------- 子进程


def _child_warmup() -> int:
    """同步线上索引、算好旧笔记的向量（参数照 `analyze._Run._index`），向量调用记到 `runs/_warmup/ledger.jsonl`。"""
    settings = get_settings()
    vault = Path(settings.vault_dir).resolve()
    live = Path(settings.relation_live_dir).resolve()
    cache = EmbedCache(live / EMBED_CACHE_FILENAME)
    try:
        ledger = Ledger(live / RUNS_DIRNAME / WARMUP_RUN_ID / LEDGER_FILENAME)
        embedder = CachedEmbedder(load_embedding_config(os.environ), cache, ledger, WARMUP_RUN_ID)
        stats = sync_index(
            live / INDEX_DB_FILENAME, vault, exclude_dirs=live_exclude_dirs(vault, os.environ), embedder=embedder
        )
    finally:
        cache.close()
    print(json.dumps({"notes": stats.scanned_notes, "embedded": stats.embedded_segment_count}), flush=True)
    return 0


def _child_analyze(note: str) -> int:
    """像后端启动那样建执行器（`main._lifespan`：先 `mark_interrupted()`），提交 `note`、等它结束。"""
    runner = AnalysisJobRunner(settings=get_settings())
    try:
        runner.mark_interrupted()
        job_id = runner.submit(note).job_id
        deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
        while True:
            job = runner.get(job_id)
            if job is not None and job.status in (AnalysisJobStatus.DONE, AnalysisJobStatus.FAILED):
                break
            if time.monotonic() > deadline:
                print(json.dumps({"job_id": job_id, "status": "timeout"}), flush=True)
                return 3
            time.sleep(POLL_SECONDS)
    finally:
        runner.stop(timeout=RUNNER_STOP_SECONDS)
    print(json.dumps({"job_id": job_id, "status": job.status.value, "error_code": job.error_code}), flush=True)
    return 0 if job.status == AnalysisJobStatus.DONE else 1


def cmd_child(args: argparse.Namespace) -> int:
    if args.role == ROLE_WARMUP:
        return _child_warmup()
    return _child_analyze(args.note)


# ---------------------------------------------------------------- 命令行


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crash_inject.py",
        description="E4b2：在编造的小库上用真实的后端代码和进程跑分析任务（对话和向量指到本机的假模型服务）。",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="{baseline}")
    baseline = commands.add_parser(
        "baseline",
        help="不出故障地分析几遍（每遍全新的目录），核对三种调用、请求数和账本、各遍的请求和提案相同。",
        description="不出故障地分析几遍（每遍全新的目录），核对三种调用都出现、假服务收到的请求数等于账本里真的发出去的行数、"
        "各遍的请求哈希序列和提案（规范化后）相同。",
    )
    baseline.add_argument("--work", type=Path, required=True, help="工作目录（新的或空的）。")
    baseline.add_argument("--passes", type=int, default=2, help="跑几遍（默认 2）。")
    # 内部用：被上面的子命令当作子进程起的那一半（`run_child`），不在帮助里列出。
    child = commands.add_parser("_child")
    child.add_argument("role", choices=(ROLE_WARMUP, ROLE_ANALYZE))
    child.add_argument("--note", default=NEW_NOTE)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
    try:
        if args.command == "_child":
            return cmd_child(args)
        return cmd_baseline(args)
    except Refused as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"拒绝：git 命令失败（退出码 {exc.returncode}）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
