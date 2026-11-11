# 向量编码(bge-m3)

管 `kb/embed_worker.py`(子进程本体)、`kb/embed_pool.py`(起停)、`kb/embedder.py`(门面)。

## 硬约束

- **向量模型跑在子进程里,不在 kb-web 进程里。** 理由只有一个:内存 —— bge-m3 一碰 MPS 就占 ~3.7 GB,每出现
  一种新的 batch 形状显存池再涨一截、**永不回落**(`ps` 的 RSS 看不出来,只表现为 swap 打满),而这笔内存**在
  进程内根本收不回**(`torch.mps.empty_cache()`、`del model` + gc、fp16 全试过,别再试)。**进程边界是唯一可靠
  的回收手段。**
- **生命周期三件事都不能少**:懒起(第一次编码才 spawn)、空闲 `KB_EMBED_IDLE_SECONDS`(默认 600)秒自杀、批量
  任务结束时由 `embed_pending_chunks` 显式收掉。子进程 stdin 读到 EOF 就退出,所以父进程怎么死都不会留孤儿;
  它自己 `start_new_session=True`,不会被打给父进程组的信号在编码半途打断。
- **批量写向量一律走 `embedder.embed_pending_chunks(conn, progress)`**,别再抄「取无向量 chunk → 分批 → 写回 →
  commit」那个循环 —— 各处各抄一份,改一处漏两处。
- **`KB_EMBED_BATCH_BUDGET` 决定峰值内存**(注意力张量随文本长度平方涨,显存池会涨到见过的最大批次那个规模)。
  取 8×768² 是拐点:32×768² 峰值 17.0 GB / 14.7 chunk·s⁻¹,8×768² 8.7 GB / 9.0,4×768² 8.0 GB / 8.8。
  **改这个值不需要 reembed**(新旧预算出来的向量余弦相似度 min 0.99999994)。
- **协议是「4 字节小端长度 + 载荷」的帧,向量帧的长度前缀必须被吃掉。** 按 `n*dim*4` 裸读会让整批向量平移
  4 字节(余弦相似度掉到 0),剩的 4 字节还会把下一个请求的帧同步带歪,而错位之后的 read 会**永久阻塞**、且是
  攥着锁阻塞的,搜索和索引一起冻住。所以父进程侧的读带帧长上限(`_MAX_FRAME`)和超时
  (`KB_EMBED_REQUEST_TIMEOUT`),把「挂住」变成「报错重试」。回归 `tests/test_embed_pool.py`(stub worker,不加载
  真模型)。
- **已知遗留**:`kb-mcp` 有好几个进程,各自会起自己的 worker(都命中 3.7 GB)。空闲超时能兜住,但同时活跃时
  仍是几倍开销;让它们共用一个常驻 worker(socket + 守护进程)没做。
