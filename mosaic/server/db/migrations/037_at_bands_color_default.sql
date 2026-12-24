-- 空三默认只解 Color。已保存的方案值不动；没写过这个参数的方案跟新默认走。
UPDATE param_definitions
SET default_value = '["Color"]'::jsonb,
    description = $d$参与空三的波段。默认只解 Color。留空也只解 Color。仍提交这 8 个旧默认名时，数据里每个波段都提特征、匹配和平差。改成别的列表（例如 Color 与 800nm）时只解列出的波段；列表必须包含 Color。未列入的波段不做空三，正射时外方位从 Color 迁出。正射出哪些波段仍由「正射波段」决定。$d$
WHERE key = 'at_bands';
