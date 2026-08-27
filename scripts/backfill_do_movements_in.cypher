// Create missing DO_MOVEMENTS_IN from document Движения.
// Safe to re-run: MERGE. Does not delete existing RS/RN edges.
MATCH (d:MetadataObject {category_name: 'Документы'})
WHERE d['Движения'] IS NOT NULL
WITH d,
  CASE
    WHEN valueType(d['Движения']) STARTS WITH 'LIST'
      THEN [x IN d['Движения'] | toString(x)]
    ELSE split(replace(toString(d['Движения']), '\n', '|'), '|')
  END AS items
UNWIND items AS raw
WITH d, trim(raw) AS item
WHERE item CONTAINS '.'
WITH d,
  split(item, '.')[0] AS prefix,
  substring(item, size(split(item, '.')[0]) + 1) AS reg_name
WITH d, prefix, reg_name,
  CASE prefix
    WHEN 'РегистрСведений' THEN 'РегистрыСведений'
    WHEN 'РегистрНакопления' THEN 'РегистрыНакопления'
    WHEN 'РегистрБухгалтерии' THEN 'РегистрыБухгалтерии'
    WHEN 'РегистрРасчета' THEN 'РегистрыРасчета'
    ELSE null
  END AS reg_cat
WHERE reg_cat IS NOT NULL AND reg_name <> ''
MATCH (r:MetadataObject {
  project_name: d.project_name,
  config_name: d.config_name,
  category_name: reg_cat,
  name: reg_name
})
MERGE (d)-[rel:DO_MOVEMENTS_IN]->(r)
ON CREATE SET
  rel.`ВидРегистра` = prefix,
  rel.`Проведение` = d['Проведение'],
  rel.`ЗаписьДвиженийПриПроведении` = d['ЗаписьДвиженийПриПроведении'],
  rel.`УдалениеДвижений` = d['УдалениеДвижений']
RETURN count(*) AS linked;
