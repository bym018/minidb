# MiniDB 用户手册

在 Linux 项目目录使用 Python 3.8+ 运行，无第三方依赖。第一次执行 SQL 时自动创建数据库。用一个新的数据库文件运行演示，脚本最后会删除示例表。

```sh
python3 minidb.py --db demo.db < demo.sql
python3 minidb.py --db grades.db -e "CREATE TABLE exams (id INT, score INT DEFAULT 0)"
python3 minidb.py --db grades.db -e "INSERT INTO exams (id) VALUES (7); SELECT * FROM exams"
```

最后一条查询返回 `{"columns": ["id", "score"], "rows": [[7, 0]]}`。每条成功语句输出一行 JSON。错误写到 stderr 并以状态 1 退出，脚本中此前已提交的修改保留。默认数据库是当前目录的 mini.db。直接从终端输入时按 Ctrl-D 执行整段输入。

| 操作 | 语法示例 |
|---|---|
| 创建表 | CREATE TABLE t (id INT PRIMARY KEY, label TEXT DEFAULT '空') |
| 加列或删列 | ALTER TABLE t ADD COLUMN n INT DEFAULT 0 或 ALTER TABLE t DROP COLUMN n |
| 删除整表 | DROP TABLE t |
| 批量插入 | INSERT INTO t (id, label) VALUES (1, 'a'), (2, 'b') |
| 查询 | SELECT id, label FROM t WHERE id >= 1 |
| 修改一列 | UPDATE t SET label = 'b' WHERE id = 1 |
| 删除记录 | DELETE FROM t WHERE id = 1 |

语句以分号分隔，末尾分号可省略。支持 -- 行注释。标识符由 ASCII 字母、数字和下划线组成，首字符不能是数字，大小写等价。字符串用单引号，内部单引号写两次。省略插入列清单时按建表列顺序提供所有值。显式指定部分列时，其余列使用默认值，未声明默认值则填 NULL。加列时给已有记录填相同默认值。

查询、修改和删除的 WHERE 支持比较、`IS NULL`、`IS NOT NULL`、`AND`、`OR` 和括号。AND 优先于 OR。普通比较遇到 NULL 产生未知值，只有条件为真才命中。省略 WHERE 会选中全部记录。

类型为 INT、REAL、TEXT。REAL 使用有限的双精度浮点数。列可声明 PRIMARY KEY、UNIQUE、NOT NULL 和 DEFAULT。UNIQUE 允许多个 NULL。批量 INSERT 中任一行失败会撤销整条语句。

## 多表查询和汇总

```sql
SELECT s.name, COUNT(e.student_id) AS courses, SUM(e.credits) AS credits
FROM students AS s
LEFT JOIN enrollments AS e ON s.id = e.student_id
GROUP BY s.id, s.name
ORDER BY courses DESC, s.name ASC
LIMIT 10;
```

- `JOIN` 与 `INNER JOIN` 等价。每个 `ON` 支持一个列间比较。INT 和 REAL 可以互相比较，TEXT 与 TEXT 比较。多表同名列用 `表名.列名` 或 `别名.列名` 消除歧义。
- `LEFT JOIN` 保留左侧未匹配记录，右侧列为 NULL。`COUNT(*)` 统计行，`COUNT(列)` 统计非 NULL 值。 `SUM` 接受 INT 和 REAL 列，没有非 NULL 输入时返回 NULL。
- 分组或聚合查询中的非聚合列必须出现在 `GROUP BY` 中。无分组的聚合即使输入为空也返回一行。
- `ORDER BY` 支持多列、`ASC`、`DESC`、聚合表达式和显式输出别名。升序时 NULL 在前，降序时在后。`LIMIT` 接受非负整数，在排序后生效。

## 主键和事务

建表时可在一个列定义中写 `PRIMARY KEY`。该列不能为 NULL，同一张表内不能有重复键值，也不能用 `ALTER TABLE` 删掉主键列。旧表可以继续按原样使用。

在同一次命令行调用或同一个 SQL 脚本中，用 `BEGIN` 开启事务，`COMMIT` 提交，`ROLLBACK` 放弃。事务内查询能看到自己的修改。未开启事务时，每条写语句自动提交。

```sql
BEGIN;
UPDATE exams SET score = 90 WHERE id = 7;
SELECT * FROM exams WHERE id = 7;
ROLLBACK;
```

脚本遇到错误会退出并丢弃当前未提交事务，之前提交的修改仍保留。事务未关闭就到达输入末尾也会报错并回滚。不支持嵌套事务。

需要跳过失败语句时，用 `python3 minidb.py --db demo.db --continue-on-error < script.sql`。事务内每条语句使用保存点。失败语句的修改被撤销，后续语句仍可运行并提交。错误和语句序号写入 stderr，只要发生过错误，退出状态就是 1。无法继续读取的输入或底层数据库错误仍会终止脚本。

运行测试：`python3 -m unittest -v`。

## 存储、并发和查询计划

默认使用 Python 标准库 `sqlite3` 的 4 KiB 数据页、约 2 MiB 的每连接页缓存、WAL 和 B 树。MiniDB 继续负责 SQL 解析、类型约束和关系运算。新库以文件形式保存，旧 JSON 库首次打开会自动迁移，原文件保留为 `<数据库文件>.legacy.json`。旧版 MiniDB 如需读取原始格式，使用备份文件。

多个进程可以读同一个库，同时允许一个写事务。显式事务的第一次读取建立快照，其他进程随后提交的数据在这个快照结束前不可见。写入等待忙锁最多约 5 秒。旧读快照升级为写事务时若已发生并发提交，需要重试整个事务。

```sql
EXPLAIN SELECT score FROM exams WHERE id = 7;
EXPLAIN ANALYZE SELECT score FROM exams WHERE id = 7;
EXPLAIN ANALYZE SELECT score FROM exams WHERE score = 90;
```

在用 `id INT PRIMARY KEY` 建表后，第一个查询条件可走主键索引，按 `score` 查则扫描表。主键范围条件也可使用索引。`EXPLAIN` 只生成计划。`EXPLAIN ANALYZE` 实际运行 SELECT，返回执行计划、基表读取行数与结果行数。基表指标只统计 FROM 的首张表，单位为行。

### 二级索引与候选路径

```sql
CREATE TABLE grades (id INT PRIMARY KEY, course TEXT NOT NULL, score REAL);
INSERT INTO grades VALUES (1, 'DB', 95), (2, 'DB', 78), (3, 'Networks', 85);
CREATE INDEX ix_course ON grades(course);
CREATE INDEX ix_score ON grades(score);
EXPLAIN ANALYZE SELECT id FROM grades WHERE course = 'DB' AND score >= 90;
DROP INDEX ix_score;
```

这个例子有两条候选路径。计划会显示 `ix_course` 读到 2 条候选，`ix_score` 读到 1 条，因此选择后者，并验证完整的 WHERE 条件。探测每条候选路径时最多检查 64 条索引项，达到上限时计数表示下界。只有一个可用索引时直接选用。索引支持等值、范围和二级索引上的 IS NULL。纯 OR 条件使用表扫描。可用 `CREATE UNIQUE INDEX` 在已有列上添加唯一索引，建索引时验证已有记录。
