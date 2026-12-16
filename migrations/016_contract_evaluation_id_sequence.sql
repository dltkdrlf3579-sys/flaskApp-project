-- 포털과 동일한 DB, search_path에서 테이블 소유자로 실행한다.
-- 정상 BIGSERIAL/IDENTITY는 그대로 두고 누락된 id 시퀀스 연결만 복구한다.
DO $repair$
DECLARE
    target regclass := 'contract_evaluations'::regclass;
    ns text;
    default_expr text;
    seq regclass;
    next_id bigint;
    prior_value bigint;
    was_called boolean;
BEGIN
    LOCK TABLE contract_evaluations IN SHARE ROW EXCLUSIVE MODE NOWAIT;
    IF pg_get_serial_sequence('contract_evaluations', 'id') IS NOT NULL THEN
        RETURN;
    END IF;

    SELECT n.nspname, pg_get_expr(d.adbin, d.adrelid)
      INTO STRICT ns, default_expr
      FROM pg_class t JOIN pg_namespace n ON n.oid = t.relnamespace
      JOIN pg_attribute a ON a.attrelid = t.oid
      LEFT JOIN pg_attrdef d ON d.adrelid = t.oid AND d.adnum = a.attnum
     WHERE t.oid = target AND a.attname = 'id' AND NOT a.attisdropped
       AND a.atttypid IN ('integer'::regtype, 'bigint'::regtype)
       AND a.attidentity = '' AND a.attgenerated = '';

    IF default_expr IS NULL THEN
        -- 기존 이름의 소유 관계가 불분명하면 재사용하지 않고 별도 이름을 쓴다.
        IF to_regclass(format('%I.contract_evaluations_id_seq', ns)) IS NOT NULL THEN
            EXECUTE format('CREATE SEQUENCE %I.contract_evaluations_repaired_id_seq', ns);
            seq := format('%I.contract_evaluations_repaired_id_seq', ns)::regclass;
        ELSE
            EXECUTE format('CREATE SEQUENCE %I.contract_evaluations_id_seq', ns);
            seq := format('%I.contract_evaluations_id_seq', ns)::regclass;
        END IF;
        EXECUTE format('ALTER TABLE %s ALTER COLUMN id SET DEFAULT nextval(%L::regclass)', target, seq);
    ELSE
        -- 기존 DEFAULT가 참조하는 단독 시퀀스만 재연결한다.
        SELECT s.oid::regclass INTO STRICT seq
          FROM pg_attrdef d
          JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
          JOIN pg_depend dep ON dep.classid = 'pg_attrdef'::regclass AND dep.objid = d.oid
          JOIN pg_class s ON dep.refclassid = 'pg_class'::regclass AND dep.refobjid = s.oid
         WHERE d.adrelid = target AND a.attname = 'id' AND s.relkind = 'S';
        IF default_expr <> format('nextval(%L::regclass)', seq)
           OR EXISTS (SELECT FROM pg_depend WHERE classid = 'pg_class'::regclass
                      AND objid = seq AND deptype IN ('a', 'i'))
           OR (SELECT count(*) FROM pg_depend WHERE refclassid = 'pg_class'::regclass
               AND refobjid = seq AND classid = 'pg_attrdef'::regclass) <> 1 THEN
            RAISE EXCEPTION 'Check custom or shared sequence for contract_evaluations.id';
        END IF;
    END IF;

    IF NOT EXISTS (SELECT FROM pg_sequence WHERE seqrelid = seq AND seqincrement = 1 AND NOT seqcycle) THEN
        RAISE EXCEPTION 'Expected a non-cycling sequence with increment 1';
    END IF;
    EXECUTE format('ALTER SEQUENCE %s OWNED BY %s.id', seq, target);
    EXECUTE format('SELECT last_value, is_called FROM %s', seq) INTO prior_value, was_called;
    SELECT greatest(coalesce(max(id), 0),
                    coalesce(max(substring(evaluation_id FROM '^CE[0-9]{4}-([0-9]+)$')::bigint), 0)) + 1
      INTO next_id FROM contract_evaluations;
    IF next_id > prior_value + was_called::integer THEN
        EXECUTE format('ALTER SEQUENCE %s RESTART WITH %s', seq, next_id);
    END IF;
END
$repair$;

SELECT current_database() AS db_name, 'contract_evaluations'::regclass::oid AS table_oid,
       pg_get_serial_sequence('contract_evaluations', 'id') AS id_sequence;
