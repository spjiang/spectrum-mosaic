-- 通用型平台：主波段和空三波段说明不再假定测区一定有 Color。
UPDATE param_definitions
SET description = $d$几何主波段，也是未参与空三的波段在正射时借用外方位的来源。留空时有 Color 用 Color；没有 Color 时用测区波长顺序中的第一个波段。空三解哪些波段由「空三波段」决定。$d$
WHERE key = 'primary_band';

UPDATE param_definitions
SET description = $d$参与空三的波段。有 Color 时默认只解 Color，留空也只解 Color。没有 Color 的纯多光谱测区，留空则解数据里实际有的波段。仍提交这 8 个旧默认名时，数据里每个波段都提特征、匹配和平差。改成别的列表时只解列出的波段；测区有 Color 时列表必须包含 Color。未列入的波段不做空三，正射时外方位从几何主波段迁出。正射出哪些波段仍由「正射波段」决定。$d$
WHERE key = 'at_bands';
