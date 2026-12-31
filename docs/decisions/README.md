# 决策记录

本目录保存需要跨任务延续的架构、数据和运维决策。文件使用 `ADR-NNNN-短标题.md` 命名。

每份 ADR 包含：

- 状态：提议、接受、替代或废弃。
- 日期和背景。
- 决策内容。
- 影响和约束。
- 何时重新评估。

当前记录：

- [ADR-0015 门店自动更新与录单保护](ADR-0015-store-update.md)

- [ADR-0013 小票合寄与分寄](ADR-0013-receipt-allocation.md) 记录小票和包裹之间的分配、校验和只读核算。
- [ADR-0012 备货通知与翠湖店本地配送](ADR-0012-inventory-delivery.md) 记录备货、扫码转单、交司机和签收的权限与状态。

- [`ADR-0010-current-effective-fulfillment-reports.md`](ADR-0010-current-effective-fulfillment-reports.md)：渠道与归属独立，以当前有效面单只读聚合，取消联动、不建设库存账。

- [`ADR-0009-immutable-fulfillment-profiles.md`](ADR-0009-immutable-fulfillment-profiles.md)：发货方案独立于门店，提交时锁定配置，历史面单和重试不随默认地址变化。

- [`ADR-0007-shipment-purpose-and-owner-kind.md`](ADR-0007-shipment-purpose-and-owner-kind.md)：分类和归属区分售后/合作，复用履约流程，内部用途与面单分离。

- [`ADR-0001-sqlite-single-instance.md`](ADR-0001-sqlite-single-instance.md)：单实例阶段继续使用 SQLite。
- [`ADR-0002-provider-confirmed-label-cancellation.md`](ADR-0002-provider-confirmed-label-cancellation.md)：只有供应商确认后才释放电子面单。
- [`ADR-0003-default-delivery-and-local-acceptance.md`](ADR-0003-default-delivery-and-local-acceptance.md)：普通改动默认提交、发布，并提供合成数据本地验收界面。
- [`ADR-0004-daily-audit-readonly-boundary.md`](ADR-0004-daily-audit-readonly-boundary.md)：日报使用独立令牌、独立只读连接和汇总白名单。
- [`ADR-0005-forward-only-audit-state-events.md`](ADR-0005-forward-only-audit-state-events.md)：用脱敏只追加状态事件提供前向完整的历史日报，迁移前数据保持部分口径。

- [小票拍照识别与查单](ADR-0014-receipt-photo.md) 约定图片隔离和单号校验。
