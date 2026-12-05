# Pylint `--context-matrix` 多部署依赖审查模式

同一份代码常常要在多套部署依赖（不同的 `roots`、不同的同名模块）下做安全
审查。普通 Pylint 运行中，astroid 的模块缓存与 `sys.path` 是全局共享的：
如果先分析了“完整依赖”上下文里的同名模块，后一个“精简依赖”上下文就可能把
本该缺失的导入当成已找到，从而漏掉 `E0401 import-error` 等诊断。

`--context-matrix FILE` 在一次命令里按 JSON 中声明的配置名，为每个上下文
建立**相互隔离**的审查环境，最后输出一份带 `context` 标注的 json2 报告。

## 命令用法

```bash
pylint --context-matrix matrix.json -j 2 -f json2
```

矩阵模式只接受以下选项（以及它们的长/短等价拼写）：

| 选项 | 说明 |
| --- | --- |
| `--context-matrix FILE` | 必填，UTF-8 JSON 矩阵文件；可用 `--context-matrix=FILE` |
| `-j N` / `--jobs N` | 正整数，可省略，默认 `1`；`0`、负数、非整数均按参数错误退出 32 |
| `-f json2` / `--output-format json2` | 矩阵模式只输出增强 json2；省略时也按 json2 输出，传其他格式退出 32 |
| `--enable=...` / `--disable=...`（含 `-e`/`-d`，可重复） | 与普通 Pylint 完全相同的消息控制，对所有上下文生效 |

不传入 `--context-matrix` 时，Pylint 的行为与原来完全一致（包括自动发现
`pylintrc`/`pyproject.toml` 等配置）。矩阵模式**不读取任何自动发现的配置
文件**，也不接受 `--rcfile`、`--load-plugins`、位置参数等其他选项；出现这些
参数、参数值非法、JSON 读取/格式/结构/重复键错误时，进程以 **32** 退出且
**stdout 不写任何内容**（错误信息只写到 stderr）。

## 矩阵文件格式

FILE 是 UTF-8 JSON，顶层是一个对象：

- 至少有一个键；每个键是**非空配置名**（即输出消息里的 `context` 和
  `statistics.byContext` 的键）；
- 每个配置组只允许 `roots` 与 `files` 两个键，二者都是**非空数组**；
- `roots`：现存目录的**绝对路径**；项目导入按这里的顺序逐个查找；
- `files`：现存普通 `.py` 文件的**绝对路径**；
- 每个文件的**真实路径**（解析符号链接后）必须位于本组某个 `roots` 的
  **真实目录**之下；
- 同一真实文件在同一组内只检查一次（重复条目、符号链接别名会去重）；同一
  文件可以在不同组中各检查一次；
- JSON 任意层级出现重复键都按格式错误处理（退出 32）。

本目录的 `matrix_dual.json` 就是一份“双配置”矩阵：`full-deployment` 的
`roots` 含 `demo/deploy_full`（提供 `depmod`），`minimal-deployment` 的
`roots` 含空的 `demo/deploy_minimal`（没有 `depmod`），两组检查同一个
`demo/app/main.py`。`matrix_dual_reordered.json` 只是调换了两个配置的顺序，
用于验证顺序无关性。

> 仓库中提交的 JSON 使用 `/workspace/examples/...` 绝对路径；在其他检出位置
> 运行可使用下面的 `run_demo.sh`，它会按脚本所在目录重新生成绝对路径矩阵。

## 输出格式

stdout 是一份 json2 文档，消息结构与普通 `pylint -f json2` 相同，只是每条
消息多出 `context` 字段：

```json
{
    "messages": [
        {
            "context": "minimal-deployment",
            "type": "error",
            "symbol": "import-error",
            "messageId": "E0401",
            "path": "/workspace/examples/context_matrix/demo/app/main.py",
            "message": "Unable to import 'depmod'",
            "...": "其余 json2 字段保持不变"
        }
    ],
    "statistics": {
        "messageTypeCount": {
            "fatal": 0, "error": 1, "warning": 0,
            "refactor": 0, "convention": 0, "info": 0
        },
        "modulesLinted": 2,
        "score": 0,
        "byContext": {
            "full-deployment": {
                "fatal": 0, "error": 0, "warning": 0,
                "refactor": 0, "convention": 0, "info": 0
            },
            "minimal-deployment": {
                "fatal": 0, "error": 1, "warning": 0,
                "refactor": 0, "convention": 0, "info": 0
            }
        }
    }
}
```

- 顶层 `statistics.messageTypeCount` 按**全部报告消息**统计（与普通 json2
  的 `messageTypeCount` 结构一致）；
- `statistics.byContext` 以配置名为键，值就是 `messageTypeCount` 那样的六类
  计数（`fatal/error/warning/refactor/convention/info`）；**零诊断的组也会
  写出**全零计数；
- 进程退出码沿用 Pylint 的诊断类别状态位（`F=1, E=2, W=4, R=8, C=16, I=0`
  的按位或），按全部消息计算；例如只有一个 E0401 时退出码为 `2`，
  E + R 为 `10`，纯 convention 为 `16`，无诊断（或仅 info）为 `0`。

## 隔离、并行与确定性

- 每个配置组使用**独立的 `PyLinter`**：独立的消息状态、检查器、导入图和
  统计；组间还会清空 astroid 全局缓存与 Pylint 的 LRU 缓存，因此别组分析
  过的同名模块绝不会影响本组诊断。
- 本组项目导入只按本组 `roots` 顺序解析；不在本组任何根目录内的项目模块
  视为未找到；标准库与已安装的第三方包照常解析，找不到的导入仍报原来的
  `E0401` 等诊断。
- 循环依赖按组判定。组内 `-j > 1` 时复用 Pylint 原生并行与 map/reduce：
  同一环上的导入边即使分到不同 worker，也会在父进程合并导入图后检出
  `R0401 cyclic-import`；跨组的边属于不同的导入图，不可能拼成环。
- 所有组顺序执行，每组内部最多 `-j` 个 worker 同时检查文件，因此**整条命令
  同时检查的文件数最多为 `-j`**；只有一个组时 `-j 2` 也会并行检查多个文件。
- 调换配置顺序或改变 `-j`（`1/2/4/...`）不会改变诊断集合、分类计数与退出码
  （消息顺序允许变化；循环诊断允许从环上任意模块起头，环的规范表示会以
  最小模块名旋转）。

## 运行示例

在仓库根目录、已安装本仓库 Pylint（`pip install -e .` 或等价环境）后：

```bash
# 任务中的原始用法
pylint --context-matrix examples/context_matrix/matrix_dual.json -j 2 -f json2

# 只看导入错误与循环导入，输出更聚焦
pylint --context-matrix examples/context_matrix/matrix_dual.json \
    -j 2 -f json2 --disable=all --enable=E0401,R0401

# 调换两个配置的顺序，结果（作为多重集合）相同
pylint --context-matrix examples/context_matrix/matrix_dual_reordered.json \
    -j 1 -f json2 --disable=all --enable=E0401,R0401

# 任意检出位置的可移植演示（自动生成绝对路径矩阵）
./examples/context_matrix/run_demo.sh --disable=all --enable=E0401
```

预期聚焦输出中：`full-deployment` 组没有 `E0401`（`depmod` 由
`demo/deploy_full/depmod.py` 提供），`minimal-deployment` 组有一条
`E0401: Unable to import 'depmod'`；`statistics.byContext` 中两组计数分别
为全零和 `error: 1`，进程退出码为 `2`。

仓库内的自动化测试见 `tests/test_context_matrix.py`，覆盖输出结构、跨上下文
同名模块隔离、根顺序、跨 worker 环检测、`-j`/顺序无关性、退出状态位、全部
32 类输入错误以及符号链接去重等。
