-- 2026-12-02: bid_info 增加 region_name（地区名称），优先用源站原始地区名，缺失时按 region_code 前缀回退国标字典
-- 线上已于 2026-12-02 手动执行；新环境部署必须执行本文件

ALTER TABLE bid_info
    ADD COLUMN region_name VARCHAR(64) NULL COMMENT '地区名称' AFTER region_code;
