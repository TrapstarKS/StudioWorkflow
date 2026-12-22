CREATE TABLE IF NOT EXISTS core_counts(
    place TEXT PRIMARY KEY, total INTEGER NOT NULL DEFAULT 0,
    eligible INTEGER NOT NULL DEFAULT 0, identified INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS core_flags(
    place TEXT NOT NULL, path TEXT NOT NULL,
    eligible INTEGER NOT NULL, identified INTEGER NOT NULL,
    PRIMARY KEY(place,path)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS core_issues ON autosync(place,path) WHERE state='blocked';
CREATE INDEX IF NOT EXISTS core_pending ON autosync(place,path) WHERE state NOT IN ('synced','blocked');
CREATE INDEX IF NOT EXISTS core_exports ON package_exports(place,state,created);

-- INSERT OR REPLACE may omit DELETE triggers. Subtract the last classification explicitly.
CREATE TRIGGER IF NOT EXISTS core_script_insert AFTER INSERT ON scripts BEGIN
    UPDATE core_counts SET
        total=total+1-(SELECT count(*) FROM core_flags WHERE place=NEW.place AND path=NEW.path),
        eligible=eligible-coalesce((SELECT eligible FROM core_flags WHERE place=NEW.place AND path=NEW.path),0),
        identified=identified-coalesce((SELECT identified FROM core_flags WHERE place=NEW.place AND path=NEW.path),0)
        WHERE place=NEW.place;
    DELETE FROM core_flags WHERE place=NEW.place AND path=NEW.path;
    INSERT INTO core_flags SELECT NEW.place, NEW.path, valid,
        valid AND coalesce(json_extract(NEW.metadata,'$.script_guid'),'')<>''
        FROM (SELECT coalesce(json_extract(NEW.metadata,'$.instance_id'),'')<>''
              AND NOT coalesce(json_extract(NEW.metadata,'$.ambiguous'),0) AS valid);
    UPDATE core_counts SET
        eligible=eligible+(SELECT eligible FROM core_flags WHERE place=NEW.place AND path=NEW.path),
        identified=identified+(SELECT identified FROM core_flags WHERE place=NEW.place AND path=NEW.path),
        revision=revision+1 WHERE place=NEW.place;
END;
CREATE TRIGGER IF NOT EXISTS core_script_delete AFTER DELETE ON scripts BEGIN
    UPDATE core_counts SET total=total-1,
        eligible=eligible-coalesce((SELECT eligible FROM core_flags WHERE place=OLD.place AND path=OLD.path),0),
        identified=identified-coalesce((SELECT identified FROM core_flags WHERE place=OLD.place AND path=OLD.path),0),
        revision=revision+1 WHERE place=OLD.place;
    DELETE FROM core_flags WHERE place=OLD.place AND path=OLD.path;
END;
CREATE TRIGGER IF NOT EXISTS core_script_update AFTER UPDATE OF metadata,source ON scripts BEGIN
    UPDATE core_counts SET
        eligible=eligible-coalesce((SELECT eligible FROM core_flags WHERE place=OLD.place AND path=OLD.path),0),
        identified=identified-coalesce((SELECT identified FROM core_flags WHERE place=OLD.place AND path=OLD.path),0)
        WHERE place=OLD.place;
    UPDATE core_flags SET
        eligible=coalesce(json_extract(NEW.metadata,'$.instance_id'),'')<>''
                 AND NOT coalesce(json_extract(NEW.metadata,'$.ambiguous'),0)
        WHERE place=NEW.place AND path=NEW.path;
    UPDATE core_flags SET identified=eligible AND coalesce(json_extract(NEW.metadata,'$.script_guid'),'')<>''
        WHERE place=NEW.place AND path=NEW.path;
    UPDATE core_counts SET
        eligible=eligible+coalesce((SELECT eligible FROM core_flags WHERE place=NEW.place AND path=NEW.path),0),
        identified=identified+coalesce((SELECT identified FROM core_flags WHERE place=NEW.place AND path=NEW.path),0),
        revision=revision+1 WHERE place=NEW.place;
END;
