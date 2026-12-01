//! One requested outcome owns a typed plan. External execution follows durable intents.
use crate::{
    auth::Actor,
    compat,
    contracts::{self, Submit, Workflow},
    error::require,
    store::*,
    Error, Result,
};
use loom_domain::{
    AttemptId, Event, Fence, Job, JobId, JobState, Lane, PrincipalId, Readiness, RecoveryLease,
    RecoveryState,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
#[derive(Debug, Clone)]
pub struct Record {
    pub aggregate: Job,
    pub submitter: String,
    pub owner: String,
    pub notify: String,
    pub spec: Value,
    pub result: Option<Value>,
    pub created: f64,
    pub available: f64,
    pub order: f64,
}
impl Record {
    pub(crate) fn stage_and_lane(&self) -> (&'static str, &str) {
        match self.aggregate.state {
            JobState::Preparing => ("prepare", "cpu"),
            JobState::Queued if self.spec["profile"].get("prepare").is_some() => ("prepare", "cpu"),
            JobState::Processing => ("finalize", "cpu"),
            _ => (
                "run",
                self.spec["profile"]["runtime"]["lane"]
                    .as_str()
                    .unwrap_or("cpu"),
            ),
        }
    }
}
pub fn load(db: &Connection, id: &str) -> Result<Record> {
    let row=rows(db,"SELECT j.*,COALESCE(f.revision,r.revision,0) rust_revision,COALESCE(f.epoch,r.epoch,1) rust_epoch FROM jobs j LEFT JOIN rust_job_requests r ON r.job=j.id LEFT JOIN rust_job_fences f ON f.job=j.id WHERE j.id=?",&[&id])?.into_iter().next().ok_or_else(||Error::new("job","Job not found",404))?;
    Ok(Record {
        aggregate: Job {
            id: JobId::new(id)?,
            state: JobState::parse(row["state"].as_str().unwrap_or(""))?,
            fence: Fence {
                attempt: row["attempt"].as_str().map(AttemptId::new).transpose()?,
                revision: row["rust_revision"].as_u64().unwrap_or(0),
                epoch: row["rust_epoch"].as_u64().unwrap_or(1),
            },
            cancel_requested: row["cancel"].as_i64() == Some(1),
        },
        submitter: row["submitter"].as_str().unwrap_or("").into(),
        owner: row["owner"].as_str().unwrap_or("").into(),
        notify: row["notify"].as_str().unwrap_or("").into(),
        spec: serde_json::from_str(row["spec"].as_str().unwrap_or("{}"))?,
        result: row["result"]
            .as_str()
            .map(serde_json::from_str)
            .transpose()?,
        created: row["created"].as_f64().unwrap_or(0.),
        available: row["available_at"].as_f64().unwrap_or(0.),
        order: row["queue_order"]
            .as_f64()
            .unwrap_or(row["created"].as_f64().unwrap_or(0.)),
    })
}
pub fn transition(db: &Connection, record: &Record, event: Event) -> Result<JobState> {
    let decision = record.aggregate.decide(&record.aggregate.fence, event)?;
    let n=db.execute("UPDATE jobs SET state=?,cancel=? WHERE id=? AND state=? AND attempt IS ? AND COALESCE((SELECT revision FROM rust_job_fences WHERE job=jobs.id),(SELECT revision FROM rust_job_requests WHERE job=jobs.id),0)=? AND EXISTS(SELECT 1 FROM rust_authority WHERE epoch=?)",params![decision.state.as_str(),i64::from(decision.cancel_requested),record.aggregate.id.as_str(),record.aggregate.state.as_str(),record.aggregate.fence.attempt.as_ref().map(|s|s.as_str()),record.aggregate.fence.revision as i64,record.aggregate.fence.epoch as i64])?;
    require(n == 1, "fence", "Execution changed during transition", 409)?;
    Ok(decision.state)
}
pub fn event(db: &Connection, record: &Record, code: &str) -> Result<()> {
    let id = record.aggregate.id.as_str();
    let parent: Option<String> = db
        .query_row(
            "SELECT root FROM execution_memberships WHERE job=?",
            [id],
            |r| r.get(0),
        )
        .optional()?;
    let target = if let Some(root) = parent {
        let inserted = db.execute(
            "INSERT OR IGNORE INTO rust_node_events VALUES(?,?,?,?,?)",
            params![
                id,
                record
                    .aggregate
                    .fence
                    .attempt
                    .as_ref()
                    .map(|s| s.as_str())
                    .unwrap_or(""),
                code,
                now(),
                root
            ],
        )?;
        if matches!(code, "failed" | "interrupted" | "result_failed") {
            crate::plans::finish(db, &root)?;
        }
        if inserted == 0 {
            return Ok(());
        }
        if matches!(code, "complete" | "cancelled") && crate::plans::finish(db, &root)? {
            return Ok(());
        }
        if code == "complete" {
            let pending:bool=db.query_row("SELECT EXISTS(SELECT 1 FROM execution_memberships n JOIN jobs j ON j.id=n.job WHERE n.root=? AND j.state!='complete')",[&root],|r|r.get(0))?;
            if pending {
                return Ok(());
            }
            db.execute(
                "UPDATE job_workflows SET state='complete' WHERE id=?",
                [&root],
            )?;
            let done: bool = db.query_row(
                "SELECT EXISTS(SELECT 1 FROM events WHERE job=? AND code='complete')",
                [&root],
                |r| r.get(0),
            )?;
            if done {
                return Ok(());
            }
        } else if !matches!(code, "failed" | "interrupted" | "result_failed") {
            return Ok(());
        }
        let existing: bool = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM events WHERE job=? AND code=? AND attempt IS NULL)",
            params![root, code],
            |r| r.get(0),
        )?;
        if existing {
            return Ok(());
        }
        root
    } else {
        id.to_string()
    };
    db.execute(
        "INSERT OR IGNORE INTO events(job,target,code,created,attempt) VALUES(?,?,?,?,?)",
        params![
            target,
            record.notify,
            code,
            now(),
            if target == id {
                record.aggregate.fence.attempt.as_ref().map(|s| s.as_str())
            } else {
                None
            }
        ],
    )?;
    Ok(())
}

fn defaults(base: &Value, override_: &Value) -> Value {
    if let (Some(base), Some(over_)) = (base.as_object(), override_.as_object()) {
        let mut result = base.clone();
        for (k, v) in over_ {
            result.insert(
                k.clone(),
                defaults(result.get(k).unwrap_or(&Value::Null), v),
            );
        }
        json!(result)
    } else {
        override_.clone()
    }
}
fn requested_match(db: &Connection, old: &Record, v: &Submit) -> Result<bool> {
    // Compare the accepted request, independent of later Profile or Scenario revisions.
    if let Some(raw) = db
        .query_row(
            "SELECT request FROM rust_job_requests WHERE job=?",
            [old.aggregate.id.as_str()],
            |r| r.get::<_, String>(0),
        )
        .optional()?
    {
        let previous: Submit = contracts::decode(serde_json::from_str(&raw)?)?;
        return Ok(serde_json::to_value(previous)? == serde_json::to_value(v)?);
    }
    let source: Option<String> = db
        .query_row(
            "SELECT spec FROM job_revisions WHERE job=? AND revision=0",
            [old.aggregate.id.as_str()],
            |r| r.get(0),
        )
        .optional()?;
    let source: Value = source
        .map(|s| serde_json::from_str(&s))
        .transpose()?
        .unwrap_or_else(|| old.spec.clone());
    let params = defaults(
        source["profile"].get("defaults").unwrap_or(&json!({})),
        &v.params,
    );
    let mut deps = v.depends_on.clone();
    deps.sort();
    let recorded = source
        .get("_requested_dependencies")
        .or_else(|| source.get("depends_on"))
        .cloned()
        .unwrap_or(json!([]));
    Ok(source["kind"] == v.kind
        && source["owner"] == v.owner
        && source["notify"] == v.notify
        && source["params"] == params
        && source.get("category").unwrap_or(&json!("other")) == &json!(v.category)
        && source["execution_mode"] == json!(v.execution_mode)
        && source["gpu_access"] == json!(v.gpu_access)
        && source["outcome"] == json!(v.outcome)
        && source["pilot"] == json!(v.pilot)
        && source.get("execution").unwrap_or(&Value::Null) == &v.execution
        && source.get("output_storage").unwrap_or(&json!("data/0")) == &json!(v.output_storage)
        && recorded == json!(deps)
        && source
            .get("_requested_presentation")
            .unwrap_or(&source["presentation"])
            == &json!(v.presentation)
        && source.get("consolidates").unwrap_or(&json!([])) == &json!(v.consolidates)
        && source
            .get("scenario_ref")
            .filter(|r| !r.is_null())
            .map(|r| json!({"id":r["id"],"revision":r["revision"]}))
            == v.scenario_ref.as_ref().map(|r| json!(r)))
}
pub(crate) fn validate_pilot(spec: &Value) -> Result<()> {
    let pilot = &spec["pilot"];
    require(
        if spec["execution_mode"] == "pilot" {
            ["preflight_for", "reduced_scope"]
                .iter()
                .all(|key| pilot[*key].as_str().is_some_and(|s| !s.trim().is_empty()))
        } else {
            pilot.is_null()
        },
        "pilot_scope",
        "Pilot requires the intended full run and the scope reduced for this preflight",
        400,
    )
}
fn prepare(
    db: &Connection,
    config: &Config,
    bulk: &std::path::Path,
    actor: &Actor,
    request: &Value,
) -> Result<Value> {
    let v: Submit = contracts::decode(request.clone())?;
    if v.owner == "system" {
        crate::system_ownership::require_admin(config, actor)?;
    }
    require(
        v.params.is_object(),
        "params",
        "Job params must be an object",
        400,
    )?;
    for identity in [&v.key, &v.owner, &v.notify] {
        JobId::new(identity.clone())?;
    }
    let mut spec = serde_json::to_value(&v)?;
    let mut presentation = v.presentation.clone().unwrap_or_default();
    if v.presentation.is_none() && v.kind == "cpu.smoke" {
        presentation.scope = "operations".into();
        presentation.role = "test".into();
    }
    spec["presentation"] = json!(presentation);
    spec["_requested_presentation"] = json!(v.presentation);
    let mut requested = v.depends_on.clone();
    requested.sort();
    spec["_requested_dependencies"] = json!(requested);
    if let Some(reference) = v.scenario_ref.as_ref() {
        spec["scenario_ref"] = crate::scenario::pin(db, reference)?;
    }
    let (_, store) = crate::storage::output_store(config, bulk, &v.output_storage, None)?;
    spec["_output_storage_id"] = json!(store);
    if v.kind == "cpu.smoke" {
        contracts::validate(
            &json!({"type":"object","properties":{"seconds":{"type":"integer","minimum":0,"maximum":20},"fail":{"type":"boolean"}},"required":["seconds","fail"],"additionalProperties":false}),
            &v.params,
        )?;
    } else {
        let p = crate::software::profile(db, config, &v.kind)?
            .ok_or_else(|| Error::input("Installed Profile not found"))?;
        crate::software::validate_profile(&p)?;
        spec["params"] = defaults(p.get("defaults").unwrap_or(&json!({})), &v.params);
        contracts::validate(&p["params_schema"], &spec["params"])?;
        spec["profile"] = p;
    }
    let mut dependencies = v.depends_on.clone();
    for (name, prefix) in spec["profile"]["inputs"].as_object().into_iter().flatten() {
        let value = &spec["params"][name];
        let object = value
            .as_object()
            .ok_or_else(|| Error::input("Declared input must be a locator or upstream entity"))?;
        require(
            value.get("member").is_none_or(Value::is_string),
            "input",
            "Input member must be a string",
            400,
        )?;
        if matches!(object.len(), 2 | 3)
            && value["job"].is_string()
            && value["entity"].is_string()
            && object
                .keys()
                .all(|k| ["job", "entity", "member"].contains(&k.as_str()))
        {
            let job = value["job"].as_str().unwrap();
            if !dependencies.iter().any(|d| d == job) {
                dependencies.push(job.into());
            }
        } else if object
            .keys()
            .all(|k| ["artifact", "member"].contains(&k.as_str()))
            && value["artifact"].is_object()
        {
            require(
                value["artifact"]["id"].is_string()
                    && value["artifact"]["revision"]
                        .as_i64()
                        .is_some_and(|v| v > 0),
                "input",
                "Exact artifact revision and optional member required",
                400,
            )?;
            let source: Option<Option<String>> = db
                .query_row(
                    "SELECT job FROM all_entity_revisions WHERE id=? AND revision=?",
                    params![
                        value["artifact"]["id"].as_str(),
                        value["artifact"]["revision"].as_i64()
                    ],
                    |r| r.get(0),
                )
                .optional()?;
            require(
                source.is_some(),
                "input",
                "Artifact revision not found",
                404,
            )?;
            if let Some(Some(job)) = source {
                if !dependencies.contains(&job) {
                    dependencies.push(job);
                }
            }
        } else {
            require(
                object.len() == 4
                    && ["machine_id", "storage_id", "ref", "sha256"]
                        .iter()
                        .all(|k| object.contains_key(*k)),
                "input",
                "Invalid input locator fields",
                400,
            )?;
            require(
                value["sha256"].as_str().is_some_and(|s| {
                    s.len() == 64
                        && s.bytes()
                            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
                }),
                "input",
                "Input SHA256 required",
                400,
            )?;
            let file = crate::storage::locator(config, bulk, value)?;
            let root = if value["storage_id"] == config.storage_id {
                bulk.to_path_buf()
            } else {
                let selector = config
                    .data_stores
                    .iter()
                    .find(|(_, s)| s["storage_id"] == value["storage_id"])
                    .map(|(key, _)| key)
                    .ok_or_else(|| Error::input("Input store not configured"))?;
                crate::storage::store(config, bulk, selector, value["storage_id"].as_str())?.0
            };
            let allowed = crate::storage::prefix(
                &root,
                prefix
                    .as_str()
                    .ok_or_else(|| Error::input("Input prefix must be a string"))?,
            )?;
            require(
                file.is_file() && file.starts_with(allowed),
                "input",
                "Input unavailable or outside Profile prefix",
                403,
            )?;
        }
    }
    for d in &dependencies {
        let workflow: bool = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM job_workflows WHERE id=?)",
            [d],
            |r| r.get(0),
        )?;
        if !workflow {
            load(db, d)?;
        }
    }
    let mut preserved = vec![];
    let unique: std::collections::BTreeSet<_> = v.consolidates.iter().collect();
    require(
        unique.len() == v.consolidates.len(),
        "consolidation",
        "Duplicate source Jobs",
        400,
    )?;
    for source in &v.consolidates {
        let row = load(db, source)?;
        let source_attempt = row.aggregate.fence.attempt.as_ref().map(|a| a.as_str());
        let claimed: bool=db.query_row("SELECT EXISTS(SELECT 1 FROM jobs j,json_each(j.spec,'$.consolidates') c WHERE c.value=? AND j.state!='cancelled' AND (json_type(j.spec,'$._consolidation_sources') IS NOT 'array' OR EXISTS(SELECT 1 FROM json_each(j.spec,'$._consolidation_sources') frozen WHERE json_extract(frozen.value,'$.job')=? AND json_extract(frozen.value,'$.attempt') IS ?)) AND NOT(j.submitter=? AND j.idem=?))",params![source,source,source_attempt,actor.id,v.key],|r|r.get(0))?;
        require(
            !claimed,
            "consolidation",
            "Source Job already belongs to a consolidation",
            409,
        )?;
        require(
            row.aggregate.state == JobState::Complete
                && row.owner == v.owner
                && row
                    .result
                    .as_ref()
                    .is_some_and(|r| r["artifact_ready"] == true),
            "consolidation",
            "Only completed source execution can be reused",
            409,
        )?;
        preserved.push(json!({"job":source,"attempt":row.aggregate.fence.attempt.as_ref().map(|a|a.as_str()),"result":row.result}));
        if !dependencies.contains(source) {
            dependencies.push(source.clone());
        }
    }
    if !preserved.is_empty() {
        spec["_consolidation_sources"] = json!(preserved);
    }
    spec["depends_on"] = json!(dependencies);
    let policy = spec["execution"].as_object().cloned().unwrap_or_default();
    let max = spec["profile"]["limits"]["max_attempts"]
        .as_u64()
        .unwrap_or(2);
    let timeout = spec["profile"]["limits"]["timeout_seconds"]
        .as_u64()
        .unwrap_or(30);
    require(
        policy
            .get("max_attempts")
            .and_then(Value::as_u64)
            .unwrap_or(1)
            <= max
            && policy
                .get("timeout_seconds")
                .and_then(Value::as_u64)
                .unwrap_or(timeout)
                <= timeout,
        "limits",
        "Execution exceeds Profile limits",
        400,
    )?;
    require(
        !actor.id.is_empty(),
        "principal",
        "Authenticated actor required",
        403,
    )?;
    if let Some(outcome) = &v.outcome {
        let preview = crate::plans::preview_outcome(db, outcome)?;
        crate::plans::check_execution(&spec, "", &spec)?;
        spec["science_digest"] = preview["science_digest"].clone();
    }
    if let Some(access) = &v.gpu_access {
        require(
            spec["profile"]["runtime"]["lane"] == "gpu",
            "gpu_access",
            "GPU access requires a GPU Profile",
            400,
        )?;
        require(
            access["mode"] != "shared" || access["memory_mib"].as_u64().is_some_and(|n| n > 0),
            "gpu_access",
            "Shared GPU access requires a memory reservation",
            400,
        )?;
    }
    crate::reporting::validate_plan(db, &spec)?;
    Ok(spec)
}
fn insert(db: &Connection, actor: &Actor, raw: &Value, spec: &Value) -> Result<String> {
    active(db)?;
    let key = spec["key"]
        .as_str()
        .ok_or_else(|| Error::input("Submission key required"))?;
    let existing: Option<String> = db
        .query_row(
            "SELECT id FROM jobs WHERE submitter=? AND idem=?",
            params![actor.id, key],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(existing) = existing {
        require(
            requested_match(db, &load(db, &existing)?, &contracts::decode(raw.clone())?)?,
            "idempotency_conflict",
            "Submission key reused for another request",
            409,
        )?;
        return Ok(existing);
    }
    let id = id();
    let created = now();
    let mut order: f64 = db.query_row(
        "SELECT max(COALESCE(queue_order,created)) FROM jobs",
        [],
        |r| Ok(r.get::<_, Option<f64>>(0)?.unwrap_or(created).max(created) + 1.),
    )?;
    if spec["queue_position"] == "next" {
        order=db.query_row("SELECT COALESCE(min(COALESCE(queue_order,created)),?)-1 FROM jobs WHERE state IN ('queued','ready','blocked')",[created],|r|r.get(0))?;
    }
    db.execute("INSERT INTO jobs(id,submitter,idem,spec,owner,notify,state,created,queue_order) VALUES(?,?,?,?,?,?,'queued',?,?)",params![id,actor.id,key,compat::dump(spec),spec["owner"].as_str(),spec["notify"].as_str(),created,order])?;
    let epoch: i64 = db.query_row("SELECT epoch FROM rust_authority WHERE id=1", [], |r| {
        r.get(0)
    })?;
    db.execute(
        "INSERT INTO rust_job_requests VALUES(?,?,?,?,0,?)",
        params![id, actor.id, key, encode(raw)?, epoch],
    )?;
    db.execute(
        "INSERT INTO rust_job_fences VALUES(?,0,?)",
        params![id, epoch],
    )?;
    db.execute(
        "INSERT INTO job_revisions VALUES(?,0,?,'submission',?)",
        params![id, compat::dump(spec), created],
    )?;
    Ok(id)
}
impl Application {
    pub fn submit(&mut self, actor: &Actor, raw: Value) -> Result<Value> {
        self.submit_execution(actor, raw, false)
    }

    pub(crate) fn submit_execution(
        &mut self,
        actor: &Actor,
        raw: Value,
        standalone: bool,
    ) -> Result<Value> {
        let v: Submit = contracts::decode(raw.clone())?;
        if standalone {
            require(
                v.presentation
                    .as_ref()
                    .is_none_or(|p| p.parent_job.is_none()),
                "unit",
                "Standalone Units have no parent Job",
                400,
            )?;
        }
        if let Some(old) = self
            .db
            .query_row(
                "SELECT id FROM jobs WHERE submitter=? AND idem=?",
                params![actor.id, v.key],
                |r| r.get::<_, String>(0),
            )
            .optional()?
        {
            let is_unit: bool = self.db.query_row(
                "SELECT EXISTS(SELECT 1 FROM execution_units WHERE id=? AND job_id IS NULL)",
                [&old],
                |r| r.get(0),
            )?;
            require(
                is_unit == standalone && requested_match(&self.db, &load(&self.db, &old)?, &v)?,
                "idempotency_conflict",
                "Submission key conflict",
                409,
            )?;
            return Ok(json!({"id":old}));
        }
        validate_pilot(&raw)?;
        let mut spec = prepare(&self.db, &self.config, &self.bulk, actor, &raw)?;
        validate_new_execution(&self.db, &spec)?;
        spec["_reporting_required"] = json!(true);
        spec["_dataset_split_required"] = json!(true);
        let tx = self.transaction()?;
        let id = insert(&tx, actor, &raw, &spec)?;
        if standalone {
            enable_job_units(&tx)?;
            tx.execute(
                "INSERT INTO execution_units VALUES(?,NULL,'run',?,'run')",
                params![
                    id,
                    spec["presentation"]["label"].as_str().unwrap_or(&v.kind)
                ],
            )?;
        }
        tx.commit()?;
        Ok(json!({"id":id}))
    }
    pub fn submit_workflow(&mut self, actor: &Actor, raw: Value) -> Result<Value> {
        let v: Workflow = contracts::decode(raw.clone())?;
        if let Some((id, request)) = self
            .db
            .query_row(
                "SELECT id,request FROM job_workflows WHERE submitter=? AND key=?",
                params![actor.id, v.key],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
            )
            .optional()?
        {
            require(
                serde_json::from_str::<Value>(&request)? == raw,
                "idempotency_conflict",
                "Workflow key conflict",
                409,
            )?;
            return Ok(json!({"id":id,"nodes":workflow_ids(&self.db,&id)?}));
        }
        Err(Error::new("separate_jobs", "Submit one Job per independently scheduled execution using jobs.submit; connect Job IDs with depends_on", 409))
    }
    pub fn job_action(&mut self, actor: &Actor, action: &str, args: Value) -> Result<Value> {
        match action {
            "create" | "revise_plan" => self.write_plan(actor, action, args),
            "submit_research" | "revise_research" => self.write_research_plan(actor, action, args),
            "preview_history" => self.preview_job_history(&args),
            "preview_outcome" => crate::plans::preview_outcome(&self.db, &args["outcome"]),
            "submit" => self.submit(actor, args),
            "submit_workflow" => self.submit_workflow(actor, args),
            "get" => self.inspect_job(
                args["id"]
                    .as_str()
                    .ok_or_else(|| Error::input("Job ID required"))?,
            ),
            "list" => self.job_list(&args),
            "queue" => self.queue(),
            "cancel" => {
                let id = args["id"]
                    .as_str()
                    .ok_or_else(|| Error::input("Job ID required"))?;
                let tx = self.transaction()?;
                let root: bool = tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM job_workflows WHERE id=?)",
                    [id],
                    |r| r.get(0),
                )?;
                if root {
                    tx.execute("UPDATE job_workflows SET request=json_set(request,'$.cancel_requested',json('true')) WHERE id=? AND json_type(request,'$.plan_revision')='integer' AND state NOT IN ('complete','failed')",[id])?;
                }
                let ids = if root {
                    rows(
                        &tx,
                        "SELECT job FROM execution_memberships WHERE root=?",
                        &[&id],
                    )?
                    .iter()
                    .filter_map(|r| r["job"].as_str().map(String::from))
                    .collect()
                } else {
                    vec![id.to_string()]
                };
                for id in ids {
                    let row = load(&tx, &id)?;
                    if !matches!(
                        row.aggregate.state,
                        JobState::Complete | JobState::Cancelled
                    ) {
                        let next = transition(&tx, &row, Event::RequestCancel)?;
                        tx.execute("UPDATE recovery SET state='closed',token=NULL,deadline=NULL,hard_deadline=NULL,updated=? WHERE job=?",params![now(),id])?;
                        if next == JobState::Cancelled {
                            tx.execute("UPDATE attempts SET state='cancelled',ended=COALESCE(ended,?) WHERE id=? AND state='running'",params![now(),row.aggregate.fence.attempt.as_ref().map(|a|a.as_str())])?;
                            tx.execute("DELETE FROM result_outbox WHERE job=?", [&id])?;
                            tx.execute("UPDATE rust_effects SET state='returned' WHERE job=? AND stage='publish' AND state!='returned'",[&id])?;
                            event(&tx, &row, "cancelled")?;
                            if row.aggregate.fence.attempt.is_some() {
                                crate::execution::enqueue_hook(&tx, &load(&tx, &id)?, "on_cancel")?;
                            }
                        }
                    }
                }
                crate::plans::finish(&tx, id)?;
                tx.commit()?;
                self.job_detail(id)
            }
            "reorder" | "hold" | "resume" => self.queue_mutation(actor, action, args),
            "pause" | "resume_checkpoint" => self.checkpoint_control(actor, action, &args),
            "curate" => self.curate_research(actor, args),
            "assign_owner" => self.assign_job_owner(actor, args),
            "logs" => self.job_logs(args),
            _ => Err(Error::input("Unknown Job action")),
        }
    }
    fn queue_mutation(&mut self, actor: &Actor, action: &str, args: Value) -> Result<Value> {
        let id = args["id"]
            .as_str()
            .ok_or_else(|| Error::input("Job ID required"))?;
        let tx = self.transaction()?;
        active(&tx)?;
        let exists:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM jobs WHERE id=? UNION SELECT 1 FROM job_workflows WHERE id=?)",params![id,id],|r|r.get(0))?;
        require(exists, "job", "Job not found", 404)?;
        let control_hold = matches!(action, "hold" | "resume");
        let queue_snapshot = || {
            rows(&tx,
            "SELECT id,queue_order,queue_held FROM jobs WHERE state IN ('queued','ready','blocked')
             OR (? AND state='preparing') ORDER BY COALESCE(queue_order,created),created,id", &[&control_hold])
        };
        let before = json!(queue_snapshot()?);
        let moving = rows(&tx,
            "SELECT j.id FROM jobs j WHERE (j.id=? OR EXISTS(SELECT 1 FROM execution_memberships n WHERE n.job=j.id AND n.root=?))
             AND (j.state IN ('queued','ready','blocked') OR (? AND j.state='preparing'))
             ORDER BY COALESCE(j.queue_order,j.created),j.created,j.id", &[&id,&id,&control_hold])?
            .iter().filter_map(|r|r["id"].as_str().map(String::from)).collect::<Vec<_>>();
        let workflow_hold = if control_hold {
            tx.query_row(
                "SELECT coalesce(json_extract(request,'$.held'),0) FROM job_workflows
                 WHERE id=? AND state NOT IN ('complete','cancelled')
                 AND NOT coalesce(json_extract(request,'$.cancel_requested'),0)",
                [id],
                |row| row.get::<_, bool>(0),
            )
            .optional()?
        } else {
            None
        };
        require(
            workflow_hold.is_some() || !moving.is_empty(),
            "queue",
            "Job has no waiting execution nodes",
            409,
        )?;
        let hold = action == "hold";
        let mut workflow_changed = false;
        if let Some(previous) = workflow_hold {
            workflow_changed = previous != hold;
            if workflow_changed {
                if previous && !hold {
                    // Old releases copied a workflow hold onto its physical members.
                    // Release only the copies identified by the original queue receipt.
                    tx.execute(
                        "WITH origin AS (SELECT h.seq,h.before_order,h.after_order FROM queue_history h
                            JOIN job_workflows w ON w.id=h.job WHERE h.job=?1 AND h.action='hold'
                            AND json_extract(w.request,'$.independent_holds') IS NULL ORDER BY seq DESC LIMIT 1)
                         UPDATE jobs SET queue_held=0 WHERE id IN (
                            SELECT n.job FROM execution_memberships n JOIN origin o
                            JOIN json_each(o.before_order) b ON json_extract(b.value,'$.id')=n.job
                            JOIN json_each(o.after_order) a ON json_extract(a.value,'$.id')=n.job
                            WHERE n.root=?1 AND json_extract(b.value,'$.queue_held')=0
                              AND json_extract(a.value,'$.queue_held')=1
                              AND NOT EXISTS (SELECT 1 FROM queue_history local WHERE local.job=n.job
                                   AND local.seq>o.seq AND local.action IN ('hold','resume'))
                         )",
                        [id],
                    )?;
                }
                tx.execute(
                    "UPDATE job_workflows SET request=json_set(request,'$.held',json(?),'$.independent_holds',json('true')) WHERE id=?",
                    params![if hold { "true" } else { "false" }, id],
                )?;
            }
        } else if control_hold {
            tx.execute(
                "UPDATE jobs SET queue_held=? WHERE id=?",
                params![i64::from(hold), id],
            )?;
        } else {
            let mut ids = before
                .as_array()
                .unwrap()
                .iter()
                .filter_map(|r| r["id"].as_str().map(String::from))
                .filter(|s| !moving.contains(s))
                .collect::<Vec<_>>();
            let index = match args["position"].as_str().unwrap_or("tail") {
                "first" | "next" => 0,
                "last" | "tail" => ids.len(),
                "before" | "after" => {
                    let reference = args["reference"]
                        .as_str()
                        .ok_or_else(|| Error::input("Queue reference required"))?;
                    let references=rows(&tx,"SELECT j.id FROM jobs j WHERE j.id=? OR EXISTS(SELECT 1 FROM execution_memberships n WHERE n.job=j.id AND n.root=?)",&[&reference,&reference])?.iter().filter_map(|r|r["id"].as_str().map(String::from)).collect::<Vec<_>>();
                    let positions = ids
                        .iter()
                        .enumerate()
                        .filter(|(_, s)| references.contains(s))
                        .map(|(i, _)| i)
                        .collect::<Vec<_>>();
                    require(
                        !positions.is_empty(),
                        "queue",
                        "Queue reference is not waiting",
                        400,
                    )?;
                    if args["position"] == "before" {
                        positions[0]
                    } else {
                        positions[positions.len() - 1] + 1
                    }
                }
                _ => return Err(Error::input("Invalid queue placement")),
            };
            ids.splice(index..index, moving);
            let base = now();
            for (i, id) in ids.iter().enumerate() {
                tx.execute(
                    "UPDATE jobs SET queue_order=? WHERE id=?",
                    params![base + i as f64, id],
                )?;
            }
        }
        let after = json!(queue_snapshot()?);
        if workflow_changed || before != after {
            tx.execute("INSERT INTO queue_history(job,actor,action,recorded,reason,before_order,after_order) VALUES(?,?,?,?,?,?,?)",params![id,actor.id,action,now(),args["reason"].as_str(),encode(&before)?,encode(&after)?])?;
        }
        tx.commit()?;
        self.queue()
    }
    pub fn recover(&mut self, actor: &Actor, action: &str, args: Value) -> Result<Value> {
        let id = args["id"]
            .as_str()
            .ok_or_else(|| Error::input("Job ID required"))?;
        let config = self.config.clone();
        let bulk = self.bulk.clone();
        let preview = action == "resume" && args["preview"] == true;
        let tx = self.transaction()?;
        if action == "resume" && !preview {
            let lease = args["lease"]
                .as_str()
                .ok_or_else(|| Error::input("Lease required"))?;
            if let Some((request,result))=tx.query_row("SELECT request,result FROM rust_recovery_receipts WHERE job=? AND actor=? AND lease_hash=?",params![id,actor.id,hash(lease)],|r|Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?))).optional()? {
                require(serde_json::from_str::<Value>(&request)?==args,"idempotency_conflict","Recovery lease reused with different request",409)?;
                return Ok(serde_json::from_str(&result)?);
            }
        }
        active(&tx)?;
        let workflow: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM job_workflows WHERE id=?)",
            [id],
            |r| r.get(0),
        )?;
        require(
            !workflow,
            "recovery_unit_required",
            "Select the failed execution Unit from jobs.get",
            409,
        )?;
        if !preview {
            tx.execute("UPDATE recovery SET state='deferred',token=NULL,updated=? WHERE job=? AND state IN ('waiting','claimed') AND deadline<=?",params![now(),id,now()])?;
        }
        let row = load(&tx, id)?;
        let closed:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM execution_memberships n JOIN job_workflows w ON w.id=n.root WHERE n.job=? AND json_type(w.request,'$.plan_revision')='integer' AND (w.state IN ('complete','cancelled','failed') OR json_extract(w.request,'$.cancel_requested')=1))",[id],|r|r.get(0))?;
        require(
            !closed,
            "plan_closed",
            "Outcome is closing or terminal",
            409,
        )?;
        let rec = rows(&tx, "SELECT * FROM recovery WHERE job=?", &[&id])?
            .into_iter()
            .next()
            .ok_or_else(|| Error::conflict("No recovery incident"))?;
        let state = rec["state"].as_str().unwrap_or("");
        let rounds = rec["rounds"].as_u64().unwrap_or(0);
        let agent = PrincipalId::new(actor.id.clone())?;
        let mut lease_out = None;
        match action {
            "claim" => {
                if row.aggregate.fence.attempt.as_ref().is_some_and(|attempt| {
                    crate::diagnostics::execution_issues(&tx, id, Some(attempt.as_str()))
                        .is_ok_and(|issues| issues.is_empty())
                }) {
                    let outcome = row.result.as_ref().unwrap_or(&Value::Null);
                    if outcome["process_group_returned"] == true {
                        let failure_stage = match outcome["stage"].as_str() {
                            Some("prepare") => "prepare",
                            Some("run") => "run",
                            Some("finalize") => "finalize",
                            _ if row.aggregate.state == JobState::ResultFailed => "publish",
                            _ => "run",
                        };
                        let failure_code = match rec["reason"].as_str() {
                            Some("timeout") => "timeout",
                            Some("exit_nonzero") => "exit_nonzero",
                            Some("launch_failed") => "launch_failed",
                            Some("interrupted") => "interrupted",
                            Some("technical_failure") => "technical_failure",
                            _ if row.aggregate.state == JobState::ResultFailed => {
                                "finalization_failed"
                            }
                            _ => "execution_failed",
                        };
                        let _ = crate::diagnostics::record_execution_issue(
                            &tx,
                            &row,
                            failure_stage,
                            failure_code,
                            json!({"exit_code":outcome["exit_code"]}),
                        );
                    }
                }
                if state == "claimed" && rec["agent"] == actor.id {
                    lease_out = rec["token"].as_str().map(String::from);
                } else {
                    require(
                        state == "waiting" && rounds < 3,
                        "recovery",
                        "Recovery is not available",
                        409,
                    )?;
                    let token = crate::store::id();
                    tx.execute("UPDATE recovery SET state='claimed',agent=?,token=?,deadline=?,hard_deadline=?,updated=? WHERE job=?",params![actor.id,token,now()+900.,now()+1800.,now(),id])?;
                    lease_out = Some(token);
                }
            }
            "defer" => {
                require(
                    matches!(state, "waiting" | "claimed" | "deferred"),
                    "recovery",
                    "No active reservation",
                    409,
                )?;
                tx.execute(
                    "UPDATE recovery SET state='deferred',token=NULL,updated=? WHERE job=?",
                    params![now(), id],
                )?;
            }
            "reactivate" => {
                require(
                    state == "deferred",
                    "recovery",
                    "Only deferred recovery may be reactivated",
                    409,
                )?;
                tx.execute("UPDATE recovery SET state='waiting',agent=NULL,token=NULL,deadline=?,hard_deadline=NULL,updated=? WHERE job=?",params![now()+900.,now(),id])?;
            }
            "progress" | "resume" => {
                let token = args["lease"]
                    .as_str()
                    .ok_or_else(|| Error::input("Lease required"))?;
                RecoveryLease {
                    state: RecoveryState::parse(state)?,
                    rounds: rounds as u32,
                    agent: rec["agent"].as_str().map(PrincipalId::new).transpose()?,
                    token: rec["token"].as_str().map(String::from),
                    deadline: rec["deadline"].as_f64(),
                    hard_deadline: rec["hard_deadline"].as_f64(),
                }
                .authorize(&agent, token, now())?;
                if action == "progress" {
                    if let Some(finding) = args["finding"].as_str() {
                        require(
                            !finding.trim().is_empty(),
                            "troubleshooting",
                            "A finding cannot be blank",
                            400,
                        )?;
                        let attempt = row
                            .aggregate
                            .fence
                            .attempt
                            .as_ref()
                            .ok_or_else(|| Error::conflict("No failed Attempt"))?;
                        crate::diagnostics::add_execution_finding(
                            &tx,
                            id,
                            attempt.as_str(),
                            finding.trim(),
                        )?;
                    }
                    tx.execute(
                        "UPDATE recovery SET deadline=min(?,hard_deadline),updated=? WHERE job=?",
                        params![now() + 900., now(), id],
                    )?;
                } else {
                    require(rounds < 3, "recovery", "Recovery budget exhausted", 409)?;
                    let patch = args.get("patch").cloned().unwrap_or(json!({}));
                    require(
                        patch.is_object()
                            && patch
                                .as_object()
                                .unwrap()
                                .keys()
                                .all(|k| matches!(k.as_str(), "params" | "kind" | "execution")),
                        "recovery",
                        "Invalid recovery patch",
                        400,
                    )?;
                    let finalization = row.aggregate.state == JobState::ResultFailed;
                    let retry = if finalization {
                        Event::RetryPublication
                    } else {
                        Event::RetryExecution
                    };
                    let replacement = if finalization {
                        require(
                            patch == json!({}),
                            "recovery",
                            "Result-only retry cannot change execution inputs",
                            409,
                        )?;
                        None
                    } else {
                        let mut requested = row.spec.clone();
                        // Recompute inferred inputs while retaining only the
                        // dependencies explicitly accepted from the caller.
                        requested["depends_on"] = row
                            .spec
                            .get("_requested_dependencies")
                            .unwrap_or(&row.spec["depends_on"])
                            .clone();
                        crate::storage::output_store(
                            &config,
                            &bulk,
                            row.spec["output_storage"].as_str().unwrap_or("data/0"),
                            row.spec["_output_storage_id"].as_str(),
                        )?;
                        if let Some(reference) = requested
                            .get_mut("scenario_ref")
                            .and_then(Value::as_object_mut)
                        {
                            reference.remove("sha256");
                        }
                        requested.as_object_mut().unwrap().retain(|k, _| {
                            !matches!(
                                k.as_str(),
                                "profile"
                                    | "_requested_presentation"
                                    | "_requested_dependencies"
                                    | "_output_storage_id"
                                    | "_consolidation_sources"
                                    | "_reporting_required"
                                    | "_dataset_split_required"
                                    | "science_digest"
                            )
                        });
                        for (k, v) in patch.as_object().unwrap() {
                            requested[k] = v.clone();
                        }
                        let mut spec = prepare(&tx, &config, &bulk, actor, &requested)?;
                        if let Some(flag) = row.spec.get("_reporting_required") {
                            spec["_reporting_required"] = flag.clone();
                        }
                        if let Some(flag) = row.spec.get("_dataset_split_required") {
                            spec["_dataset_split_required"] = flag.clone();
                        }
                        if let Some((node,doc))=tx.query_row("SELECT n.node,w.request FROM execution_memberships n JOIN job_workflows w ON w.id=n.root WHERE n.job=? AND json_type(w.request,'$.plan_revision')='integer'",[id],|r|Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?))).optional()?{
                            crate::plans::check_execution(&serde_json::from_str(&doc)?,&node,&spec)?;
                        }
                        let cycle: bool = tx.query_row(
                            "WITH RECURSIVE needed(id) AS (SELECT value FROM json_each(?,'$.depends_on') UNION SELECT child.value FROM needed d JOIN jobs j ON j.id=d.id JOIN json_each(j.spec,'$.depends_on') child UNION SELECT n.job FROM needed d JOIN execution_memberships n ON n.root=d.id) SELECT EXISTS(SELECT 1 FROM needed WHERE id=?)",
                            params![encode(&spec)?,id], |r|r.get(0))?;
                        require(
                            !cycle,
                            "dependency_cycle",
                            "Recovery inputs would create a dependency cycle",
                            409,
                        )?;
                        Some(spec)
                    };
                    if preview {
                        row.aggregate.decide(&row.aggregate.fence, retry)?;
                        let spec = replacement.as_ref().unwrap_or(&row.spec);
                        let runtime = &spec["profile"]["runtime"];
                        return Ok(json!({
                            "id":id,"preview":true,"state":state,"rounds":rounds,
                            "deadline":rec["deadline"],"hard_deadline":rec["hard_deadline"],
                            "attempt":row.aggregate.fence.attempt.as_ref().map(|a|a.as_str()),
                            "mode":if finalization {"finalization"} else {"execution"},
                            "candidate":{"kind":spec["kind"],"profile_revision":spec["profile"]["revision"],
                                "profile_sha256":spec["profile"]["sha256"],"output_storage":spec["output_storage"],
                                "runtime_id":runtime["runtime_pin"]["id"].as_str().or_else(|| runtime["runtime_id"].as_str()),
                                "runtime_revision":runtime["runtime_pin"]["revision"],"runtime_sha256":runtime["runtime_pin"]["sha256"],
                                "has_prepare":spec["profile"]["prepare"].is_object()}
                        }));
                    }
                    transition(&tx, &row, retry)?;
                    if let Some(spec) = replacement {
                        if let Some(old) = &row.result {
                            tx.execute(
                                "INSERT OR IGNORE INTO attempt_results VALUES(?,?,?)",
                                params![
                                    id,
                                    row.aggregate.fence.attempt.as_ref().map(|a| a.as_str()),
                                    encode(old)?
                                ],
                            )?;
                        }
                        tx.execute(
                            "UPDATE jobs SET spec=?,result=NULL,cancel=0,available_at=0 WHERE id=?",
                            params![compat::dump(&spec), id],
                        )?;
                    } else {
                        tx.execute(
                            "UPDATE result_outbox SET retries=0,next_try=0 WHERE job=?",
                            [id],
                        )?;
                    }
                    let revision: i64 = tx.query_row(
                        "SELECT COALESCE(max(revision),0)+1 FROM job_revisions WHERE job=?",
                        [id],
                        |r| r.get(0),
                    )?;
                    tx.execute(
                        "INSERT INTO job_revisions SELECT id,?,spec,?,? FROM jobs WHERE id=?",
                        params![
                            revision,
                            args["reason"].as_str().unwrap_or("agent recovery"),
                            now(),
                            id
                        ],
                    )?;
                    tx.execute(
                        "UPDATE rust_job_fences SET revision=? WHERE job=?",
                        params![revision, id],
                    )?;
                    tx.execute(
                        "UPDATE rust_job_requests SET revision=? WHERE job=?",
                        params![revision, id],
                    )?;
                    tx.execute(
                        "UPDATE recovery SET state='pending',token=NULL,updated=? WHERE job=?",
                        params![now(), id],
                    )?;
                }
            }
            _ => return Err(Error::input("Unknown recovery action")),
        }
        tx.execute("INSERT INTO recovery_history(job,action,agent,round,recorded,detail) VALUES(?,?,?,?,?,?)",params![id,action,actor.id,rounds as i64,now(),encode(&json!({"reason":args["reason"]}))?])?;
        let mut result=rows(&tx,"SELECT state,rounds,agent,deadline,hard_deadline,reason,updated FROM recovery WHERE job=?",&[&id])?.remove(0);
        if matches!(action, "claim" | "progress") {
            result["troubleshooting"] =
                json!(crate::diagnostics::execution_issues(&tx, id, None).unwrap_or_default());
        }
        if let Some(lease) = lease_out {
            result["lease"] = json!(lease);
        }
        if action == "resume" {
            tx.execute(
                "INSERT INTO rust_recovery_receipts VALUES(?,?,?,?,?)",
                params![
                    id,
                    actor.id,
                    hash(args["lease"].as_str().unwrap_or("")),
                    encode(&args)?,
                    encode(&result)?
                ],
            )?;
        }
        tx.commit()?;
        Ok(result)
    }
    pub fn readiness(&self, record: &Record) -> Result<Readiness> {
        readiness(&self.db, record)
    }
}
pub fn readiness(db: &Connection, record: &Record) -> Result<Readiness> {
    let mut r = Readiness {
        admission_active: true,
        delayed: record.available > now(),
        ..Readiness::default()
    };
    let mode: String =
        db.query_row("SELECT mode FROM node_control WHERE id=1", [], |r| r.get(0))?;
    r.admission_active = mode == "active";
    r.operator_paused = db
        .query_row("SELECT paused FROM dispatch_control WHERE id=1", [], |r| {
            r.get::<_, i64>(0)
        })
        .optional()?
        .unwrap_or(0)
        != 0;
    (r.local_hold, r.workflow_hold) = db
        .query_row(
            "SELECT j.queue_held, EXISTS(
               SELECT 1 FROM execution_memberships n JOIN job_workflows w ON w.id=n.root
               WHERE n.job=j.id AND json_extract(w.request,'$.held')=1
             ) FROM jobs j WHERE j.id=?",
            [record.aggregate.id.as_str()],
            |row| Ok((row.get::<_, bool>(0)?, row.get::<_, bool>(1)?)),
        )
        .optional()?
        .unwrap_or_default();
    r.held = r.local_hold || r.workflow_hold;
    if record.aggregate.state == JobState::Paused {
        r.held = true;
    }
    r.output_edit_blocked = crate::output_edits::wait_reason(db, record.aggregate.id.as_str())?;
    let dependencies = if record.aggregate.state == JobState::Queued
        && record.spec["profile"].get("prepare").is_some()
    {
        record.spec["profile"]["prepare"]
            .get("depends_on")
            .unwrap_or(&record.spec["depends_on"])
    } else {
        &record.spec["depends_on"]
    };
    for dependency in dependencies.as_array().into_iter().flatten() {
        if let Some(id) = dependency.as_str() {
            if let Some(state) = db.query_row("SELECT state FROM job_workflows WHERE id=? AND json_type(request,'$.plan_revision')='integer'",[id],|r|r.get::<_,String>(0)).optional()? {
                r.dependency_pending |= state != "complete";
                r.dependency_failed |= matches!(state.as_str(), "failed" | "cancelled");
                continue;
            }
            let members = rows(
                db,
                "SELECT job FROM execution_memberships WHERE root=?",
                &[&id],
            )?;
            if !members.is_empty() {
                for member in members {
                    let upstream = load(db, member["job"].as_str().unwrap_or(""))?;
                    let available = loom_domain::dependency_available(
                        upstream.aggregate.state,
                        upstream
                            .result
                            .as_ref()
                            .is_some_and(|r| r["artifact_ready"] == true),
                    );
                    r.dependency_pending |= !available;
                    r.dependency_failed |= !available && upstream.aggregate.state.terminal();
                }
                continue;
            }
            let upstream = load(db, id)?;
            let available = loom_domain::dependency_available(
                upstream.aggregate.state,
                upstream
                    .result
                    .as_ref()
                    .is_some_and(|r| r["artifact_ready"] == true),
            );
            r.dependency_pending |= !available;
            r.dependency_failed |= !available && upstream.aggregate.state.terminal();
        }
    }
    r.recovery_reserved=db.query_row("SELECT EXISTS(SELECT 1 FROM recovery WHERE job=? AND state IN ('waiting','claimed') AND deadline>?)",params![record.aggregate.id.as_str(),now()],|r|r.get(0))?;
    let (_, lane) = record.stage_and_lane();
    Lane::parse(lane)?;
    let typed: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM execution_units WHERE id=?)",
        [record.aggregate.id.as_str()],
        |r| r.get(0),
    )?;
    r.lane_busy = if lane == "gpu" && typed {
        gpu_order_blocks(
            db,
            record,
            !r.dependency_pending
                && !r.held
                && r.admission_active
                && !r.operator_paused
                && r.output_edit_blocked.is_none(),
        )?
    } else if typed {
        crate::execution::cpu_slots_full(db)?
    } else {
        db.query_row("SELECT EXISTS(SELECT 1 FROM jobs WHERE id!=? AND state IN ('running','preparing') AND CASE WHEN state='preparing' THEN 'cpu' ELSE COALESCE(json_extract(spec,'$.profile.runtime.lane'),'cpu') END=?)",params![record.aggregate.id.as_str(),lane],|r|r.get::<_,bool>(0))?
            || crate::execution::lane_in_use(db, lane)?
    };
    Ok(r)
}
fn overlap_gpu(left: &Value, right: &Value) -> bool {
    match (left["devices"].as_array(), right["devices"].as_array()) {
        (Some(left), Some(right)) => left.iter().any(|id| right.contains(id)),
        _ => true,
    }
}

fn gpu_order_blocks(db: &Connection, record: &Record, runnable: bool) -> Result<bool> {
    if !runnable {
        return Ok(false);
    }
    let access = &record.spec["gpu_access"];
    let shared = access["mode"] == "shared";
    let candidates = rows(
        db,
        "SELECT j.id,j.spec,j.state,j.created
        FROM jobs j JOIN execution_units u ON u.id=j.id
        WHERE j.cancel=0 AND j.id<>?
        AND (j.state='running' OR (j.queue_held=0 AND NOT EXISTS(
            SELECT 1 FROM execution_memberships n JOIN job_workflows w ON w.id=n.root
            WHERE n.job=j.id AND json_extract(w.request,'$.held')=1
        )))
        AND j.state IN ('queued','ready','preparing','running')
        AND json_extract(j.spec,'$.profile.runtime.lane')='gpu'
        ORDER BY j.created,j.id",
        &[&record.aggregate.id.as_str()],
    )?;
    for candidate in candidates {
        let spec: Value = serde_json::from_str(candidate["spec"].as_str().unwrap())?;
        let other = &spec["gpu_access"];
        if !overlap_gpu(access, other) || other["mode"] == "shared" {
            continue;
        }
        if candidate["state"] == "running" {
            return Ok(true);
        }
        if crate::output_edits::wait_reason(db, candidate["id"].as_str().unwrap())?.is_some() {
            continue;
        }
        if !shared
            && (
                candidate["created"].as_f64().unwrap(),
                candidate["id"].as_str().unwrap(),
            ) < (record.created, record.aggregate.id.as_str())
        {
            return Ok(true);
        }
        if shared
            && (candidate["state"] == "ready"
                || candidate["state"] == "queued" && spec["profile"].get("prepare").is_none())
            && spec["depends_on"].as_array().is_none_or(|deps| deps.iter().all(|d|
                db.query_row("SELECT EXISTS(SELECT 1 FROM jobs WHERE id=? AND state='complete' UNION ALL SELECT 1 FROM job_workflows WHERE id=? AND state='complete')",
                    params![d.as_str(),d.as_str()],|r|r.get::<_,bool>(0)).unwrap_or(false)))
        {
            return Ok(true);
        }
    }
    Ok(false)
}

pub fn workflow_ids(db: &Connection, root: &str) -> Result<Value> {
    let mut ids = serde_json::Map::new();
    for row in rows(
        db,
        "SELECT node,job FROM execution_memberships WHERE root=? ORDER BY rowid",
        &[&root],
    )? {
        ids.insert(
            row["node"].as_str().unwrap_or("").into(),
            row["job"].clone(),
        );
    }
    Ok(json!(ids))
}

fn validate_new_execution(db: &Connection, spec: &Value) -> Result<()> {
    crate::reporting::validate_new_admission(spec)?;
    require(
        spec["scenario_ref"].is_object()
            || !crate::reporting::has_catalog_outputs(&spec["profile"]),
        "task_required",
        "Pin a Task revision before running a Profile that publishes to the research Catalog",
        400,
    )?;
    crate::reporting::validate_catalog_admission(db, spec)?;
    crate::reporting::validate_input_capacity(db, spec)
}

pub(crate) fn admit_node(
    db: &Connection,
    (config, bulk): (&Config, &std::path::Path),
    actor: &Actor,
    (root, phase): (&str, Option<&str>),
    v: &Workflow,
    n: &contracts::Node,
    nodes: &serde_json::Map<String, Value>,
) -> Result<String> {
    let mut spec = n.spec.clone();
    require(
        spec.is_object()
            && ["key", "owner", "notify", "presentation", "consolidates"]
                .iter()
                .all(|k| spec.get(k).is_none()),
        "workflow",
        "Execution identity is inherited from logical Job",
        400,
    )?;
    spec["key"] = json!(format!(
        "{}-{}",
        if phase.is_some() { "unit" } else { "workflow" },
        hash(format!("{}:{}:{}", actor.id, v.key, n.id))
    ));
    spec["owner"] = json!(v.owner);
    spec["notify"] = json!(v.notify);
    spec["presentation"] = json!({"scope":v.presentation.as_ref().map(|p|p.scope.as_str()).unwrap_or("research"),"role":"support","label":n.label});
    if phase.is_none() {
        spec["presentation"]["parent_job"] = json!(root);
    }
    if let Some(r) = &v.scenario_ref {
        spec["scenario_ref"] = json!(r);
    }
    let mut dependencies = spec["depends_on"].as_array().cloned().unwrap_or_default();
    for dependency in &n.depends_on {
        dependencies.push(
            nodes
                .get(dependency)
                .cloned()
                .ok_or_else(|| Error::input("Unknown node dependency"))?,
        );
    }
    spec["depends_on"] = json!(dependencies);
    if let Some(params) = spec["params"].as_object_mut() {
        for value in params.values_mut() {
            if value.as_object().is_some_and(|o| o.len() == 2)
                && value["node"].is_string()
                && value["entity"].is_string()
            {
                let dependency = value["node"].as_str().unwrap();
                require(
                    n.depends_on.iter().any(|d| d == dependency),
                    "workflow",
                    "Input node must be a dependency",
                    400,
                )?;
                *value = json!({"job":nodes[dependency],"entity":value["entity"]});
            }
        }
    }
    let mut frozen = prepare(db, config, bulk, actor, &spec)?;
    validate_new_execution(db, &frozen)?;
    frozen["_reporting_required"] = json!(true);
    frozen["_dataset_split_required"] = json!(true);
    let child = insert(db, actor, &spec, &frozen)?;
    if let Some(phase) = phase {
        db.execute(
            "INSERT INTO execution_units VALUES(?,?,?,?,?)",
            params![child, root, n.id, n.label, phase],
        )?;
    } else {
        db.execute(
            "INSERT INTO workflow_nodes VALUES(?,?,?,?)",
            params![root, n.id, n.label, child],
        )?;
    }
    Ok(child)
}
