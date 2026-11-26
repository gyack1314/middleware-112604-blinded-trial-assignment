# 跨站盲实验的配额分配与呈现确认

序列标识由计划端使用，演练消息不代表真实人员或采集。可用性与秒点均以到达顺序解释。

## 输入消息

每个 JSONL 文件是一段独立输入记录。每行包括整数秒点 at、消息名称 kind 与对象 record。at 代表中间件收到消息的时刻，同一秒内按行序提交。业务时间和对应回执引用写在 record 中。

- **plan**　declare trial 的每个 stratum 所用 sequences、cap、tie 顺序及站点范围。
- **arrive**　site 为 participant 在 trial 上登记 stratum，request 是签到请求。
- **show**　接待端报告 assignment 已实际呈现。assignment 在同一试验按成功授予编号。
- **return_slot**　接待端声明 assignment 的 state，never 或 unknown。never 表示已证明未呈现。
- **pause**　暂停 sequence 的新安排。
- **end**　运营将指定 stratum 移出接待范围。
- **reveal**　分析方申请 stratum 的最终序列视图。
- **restart**　协调服务重启。
- **inspect**　查站点或试验组。

## 示例

- uncertain-slot-at-close.jsonl
- slot-not-reused-across-sites.jsonl

## 读取演练资料

运行环境为 Python 3.11，只使用标准库。在根目录运行以下命令可核对文件格式及读取接口。

    python3 scenario_reader.py examples
    python3 -m unittest discover -v

资料读取器会按文件统计各类参与方消息的数量。演练记录只描述各参与方交给系统的输入。
