# 树脂冷铸 · 开切空桩清单

| 模块文件 | 规则摘要 |
| --- | --- |
| `vacuum_gate_pour` | 真空未达线禁开浇注 |
| `hardness_before_release` | 硬度样未回禁盖脱模合格 |
| `clamp_before_weight` | 模具未合模到位禁记浇注重量 |
| `archive_lock_ratio` | 浇注归档后禁改配比点 |
| `empty_scale_no_estimate` | 称重空读禁用估算树脂顶替 |
| `probe_ok_before_cure_timer` | 温控探头断禁开固化计时 |
| `dual_lane_mold_race` | 同模具双路抢占用 |
| `trial_batch_retail_tag` | 试铸件被库页标成量产合格 |
| `release_dual_stamp` | 出库缺真空加硬度双戳 |
| `wrong_pour_scrap_or_shadow` | 错浇须整模报废或影子隔离择一 |
| `no_prefill_hardness` | 合格未盖前硬度栏禁预填 |
| `pail_recipe_mismatch` | 料桶号绑错配方致错源 |
| `dual_lane_bay_race` | 双路抢固化房位 |
| `pour_return_same_pen` | 浇注重量与余料回称须同笔对齐 |
| `demold_check_next_mold` | 脱模未点检禁开下一模 |

现状：上列规则在 `backend/open_cuts/` 中仅占位注册，主链路已在 `actions_svc` / `qa` / `cure` 中实现部分子集，供后续出题嵌入。

## resincast-13 已落地：`dual_lane_bay_race` 双路抢固化房位

正确性口径：
- **甲写法**：房位入住、加热排通电与工单转固化中同一单写事务；房位已被占用则整单驳回，`casting_jobs` 正式行零改。
- **乙写法**：未确认入住只落 `bay_shadow_holds` 影子条，正式栏 `cure_bays.current_job_id` 仍为空；确认后原子升正（同事务占房、通电、转固化中并作废影子条）。
- 入住账只认一种写法，两边不得混用；正式入住行只认 `cure_bays.current_job_id`。

验收锚点：
- `tests/rc_f13_bay_jia.py`、`tests/rc_f13_heat_yi.py`、`tests/rc_f13_door_race.py`、`tests/rc_f13_pages_api.py`
- `scripts/race_rc_f13_bay_duel.py`（并发双请求对打；`--sequential` 为无锁环境退化路径）
- 北排空房门禁牌在槽内（`BAY-N2`）；南排探头失效的 `BAY-S1` 不得顶替；加热排只能对一张工单通电且通电日志带工单号；料桶不因抢房预扣；指标台在固化数不得一次加二。
