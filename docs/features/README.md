# 功能索引

此文件提供稳定的业务能力地图。功能行为发生变化时，更新对应条目；复杂功能可在本目录新增独立文档并从这里链接。

| 领域 | 当前能力 | 主要代码 |
| --- | --- | --- |
| 身份与权限 | 总部/门店登录、会话、门店数据隔离 | `server.py`, `database.py` |
| 门店与商品 | 门店维护、商品维护、Excel 导入、条码标识、[共用原码的历史名称展示](fulfillment-reports.md) | `database.py`, `xlsx_importer.py`, `static/app.js`, `catalog_names_test.py` |
| [门店自动更新](../decisions/ADR-0015-store-update.md) | 空闲时切换新版本，录单、相机、核对及未确认提交期间保留页面 | `server.py`, `static/store-update.js`, `store_update_browser_test.py` |
| [拍照与扫码录单试点](receipt-intake.md) | 按店绑定授权，统一拍照与输入查单、按收银店外派、多票合寄、多地址分寄、逐地址加赠和独立备注、已开通门店普通寄件强制查单 | `pospal_receipts.py`, `receipt_photo.py`, `static/receipts.js`, `receipt_browser_check.py` |
| [发货单](shipment-pagination.md) | 门店创建、选品局部即时更新、近期记录独立读取、服务端分页看板、筛选、编辑限制、总部处理 | `database.py`, `server.py`, `static/app.js` |
| [收件信息编辑](recipient-editing.md) | 总部/本店待处理订单姓名电话地址编辑、取号锁定、并发冲突与旧预览保护 | `database.py`, `server.py`, `static/app.js` |
| [售后与合作发货](special-shipments.md) | [退回及物流核算依据](../decisions/ADR-0018-returns-projection.md)、 补发/换货/博主/样品分类、合作团队隔离、同店关联、临时物料、幂等提交和分类统计 | `shipment_types.py`, `database.py`, `server.py`, `static/special.js` |
| [退货单](return-carrier-autodetect.md) | 门店创建、单号去空白与查重、快递公司自动识别、总部看板、商品快照、退货物流 | `database.py`, `tracking.py`, `server.py`, `static/app.js` |
| [发货与签收时间完整性](shipment-time-integrity.md) | 写入约束、证据等级、历史聚合预览与受控修复 | `database.py`, `tracking.py`, `manage.py` |
| 物流 | 快递100查询、自动/手动同步、签收更新 | `tracking.py`, `server.py` |
| [电子面单与发货方案](fulfillment-profiles.md) | 版纳圆通仅保留历史，昆明中通/昆明顺丰手动选择且保留跨页勾选、顺丰取号描述与商品区分离、菜鸟授权、模板保护、网点余额、不可变批次配置、取消、复打 | `fulfillment_profiles.py`, `shipping.py`, `database.py`, `server.py` |
| 打印 | 待打印选择、PDF 合并、打印状态、单张复打；线香“雨林与苔藓”缩略时固定为“雨林苔藓”，不与“雨林古檀”混淆 | `shipping.py`, `label_pdf.py`, `server.py`, `static/app.js` |
| [双渠道发货统计](fulfillment-reports.md) | 版纳/昆明、门店商品/每日汇总、有效面单取消联动、只读共享聚合提速与四表 Excel | `fulfillment_reports.py`, `static/reports.js`, `server.py` |
| [任务可靠性与失败提示](task-reliability.md) | 面单短暂故障重试、中断恢复、分类异常角标、60 秒刷新、人工确认与操作指引 | `database.py`, `shipping.py`, `server.py`, `static/app.js` |
| [操作体验与后台稳定性](experience-reliability.md) | 分阶段开发：局部更新、输入保护、持久查询、分页范围一致性、容量保护及证据完整性 | `tracking_queue.py`, `database.py`, `server.py`, `static/app.js` |
| [脱敏业务日报](daily-audit.md) | 独立 Bearer 鉴权、只读汇总、历史日末、脱敏失败与时间证据、连接双采样/容量基线、高精度打印时间、延迟套餐限制分类及网站状态/采集完整性分离 | `database.py`, `server.py`, `tools/scentpool_daily_audit_probe.py`, `daily_audit_test.py`, `daily_audit_probe_test.py` |
| 导出 | CSV/XLSX、门店和日期命名、商品分类换行 | `server.py` |
| 数据安全 | SQLite 在线备份、恢复保护、完整性检查 | `database.py`, `manage.py`, `server.py` |
| [进销存联动](inventory-integration.md) | 独立令牌、带恢复检查点的脱敏状态流、补货与渠道备货、扫码转单、翠湖店货拉拉、总部混合打单、逐单实发确认及取消保护 | `inventory_integration.py`, `inventory_integration_test.py`, `static/app.js` |
| 运维 | 健康检查、进程与 SQLite 连接诊断、慢请求、资源限制 | `server.py`, `database.py`, `render.yaml`, `OPERATIONS.md` |

## 新增功能文档要求

当功能跨越多个模块、引入外部接口、改变状态机或需要生产迁移时，在本目录新增文档，至少包含：

- 用户和业务目标。
- 数据模型和状态流转。
- 权限边界。
- API 或页面变化。
- 失败与恢复路径。
- 验收与测试。
- 部署、迁移和回滚影响。
