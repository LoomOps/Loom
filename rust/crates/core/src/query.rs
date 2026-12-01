//! Read models project committed facts and never schedule or repair work.
use crate::{
    auth::Actor,
    contracts,
    error::require,
    jobs::{self, Record},
    store::*,
    Error, Result,
};
use loom_domain::{union_intervals, JobState};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
// Follow only completed, frozen Attempt membership. UNION terminates even if a
// separately imported/corrupt graph contains a cycle; a cycle has no terminal root.
pub(crate) const CONSOLIDATION_CTE: &str = r#"WITH RECURSIVE
consolidation_edges(source,source_attempt,target,target_attempt) AS MATERIALIZED (
 SELECT json_extract(src.value,'$.job'),json_extract(src.value,'$.attempt'),j.id,j.attempt
 FROM jobs j,json_each(j.spec,'$._consolidation_sources') src
 WHERE j.state='complete' AND json_extract(j.result,'$.artifact_ready')=1
), consolidation_paths(source,source_attempt,target,target_attempt) AS (
 SELECT * FROM consolidation_edges
 UNION
 SELECT p.source,p.source_attempt,e.target,e.target_attempt
 FROM consolidation_paths p JOIN consolidation_edges e ON e.source=p.target AND e.source_attempt IS p.target_attempt
), consolidation_roots AS MATERIALIZED (
 SELECT p.* FROM consolidation_paths p WHERE NOT EXISTS(
 SELECT 1 FROM consolidation_edges e WHERE e.source=p.target AND e.source_attempt IS p.target_attempt)
)"#;
pub(crate) const JOB_LINKS_CTE: &str = r#"job_links AS MATERIALIZED (
 SELECT j.id,COALESCE(w.root,json_extract(json_patch(COALESCE(json_extract(j.spec,'$.presentation'),'{}'),COALESCE(o.presentation,'{}')),'$.parent_job')) parent
 FROM (SELECT id,spec FROM jobs UNION ALL SELECT id,request FROM job_workflows) j
 LEFT JOIN research_overlays o ON o.kind='job' AND o.id=j.id
 LEFT JOIN execution_memberships w ON w.job=j.id
)"#;
struct FrozenExecution {
    job: String,
    attempt: Option<loom_domain::AttemptId>,
    created: f64,
    label: Value,
}

impl Application {
    // Presentation links describe an outcome's preparation/follow-up history.
    // They never become scheduler dependencies or accepted execution membership.
    pub(crate) fn job_parent(&self, id: &str) -> Result<Option<String>> {
        Ok(self.db.query_row(
            "SELECT COALESCE((SELECT root FROM execution_memberships WHERE job=?),json_extract(json_patch(COALESCE(json_extract(j.spec,'$.presentation'),'{}'),COALESCE(o.presentation,'{}')),'$.parent_job')) FROM (SELECT id,spec FROM jobs UNION ALL SELECT id,request FROM job_workflows) j LEFT JOIN research_overlays o ON o.kind='job' AND o.id=j.id WHERE j.id=?",
            params![id,id], |r| r.get(0),
        ).optional()?.flatten())
    }
    pub(crate) fn job_family_root(&self, id: &str) -> Result<String> {
        let mut root = id.to_string();
        let mut seen = std::collections::BTreeSet::new();
        loop {
            require(
                seen.insert(root.clone()),
                "presentation",
                "Cyclic parent Job binding",
                409,
            )?;
            match self.job_parent(&root)? {
                Some(parent) => root = parent,
                None => return Ok(root),
            }
        }
    }
    pub(crate) fn preview_job_history(&self, args: &Value) -> Result<Value> {
        let mut review = Vec::new();
        for id in args["ids"].as_array().unwrap() {
            let key = id.as_str().unwrap();
            let record = self.job_detail(key)?;
            let membership = &record["execution_membership"];
            let target = &record["consolidation"]["consolidated_into"];
            let presentation = &record["presentation"]["parent_job"];
            let authority = if record["migration"]["read_only"] == true {
                "preserved"
            } else if record["entry_type"] == "unit" {
                "unit"
            } else if record["entry_type"] == "job" {
                "job"
            } else if membership.is_object() {
                "workflow_node"
            } else if record["workflow"] == true {
                "workflow"
            } else if target.is_string() {
                "consolidated_source"
            } else {
                "independent"
            };
            review.push(json!({"id":key,"state":record["state"],"recorded_attempt":record["attempt"],
                "authority":authority,"execution_membership":membership,
                "consolidation":record["consolidation"],"presentation_parent":presentation,
                "source":record["loom_history"],"runtime_pins":crate::runtime::profile_runtime_refs(&record["spec"]["profile"]),
                "review_required":(authority=="preserved" || authority=="independent") && presentation.is_string()}));
        }
        Ok(json!({"records":review,"changes":[]}))
    }
    pub fn inspect_job(&self, id: &str) -> Result<Value> {
        let mut detail = self.job_detail(id)?;
        if detail["entry_type"].is_string() {
            return Ok(detail);
        }
        let root = self.job_family_root(id)?;
        let members = rows(&self.db,
            &format!("WITH RECURSIVE {JOB_LINKS_CTE}, family(id) AS (SELECT ? UNION SELECT l.id FROM job_links l JOIN family f ON l.parent=f.id) SELECT l.id,l.parent,EXISTS(SELECT 1 FROM execution_memberships n WHERE n.job=l.id) execution_node,(SELECT count(*) FROM family) total FROM family f JOIN job_links l ON l.id=f.id ORDER BY l.id LIMIT 201"),
            &[&root])?;
        let total = members
            .first()
            .and_then(|m| m["total"].as_u64())
            .unwrap_or(0);
        let mut related = vec![];
        for member in members.into_iter().take(200) {
            let child = self.job_detail(member["id"].as_str().unwrap())?;
            related.push(json!({"id":member["id"],"parent":member["parent"],"relation":if member["execution_node"]==1 {"execution_node"} else {"presentation"},"label":child["presentation"].get("label").or_else(||child["spec"].get("label")).or_else(||child["spec"].get("kind")),"state":child["state"],"attempt":child["attempt"],"profile":child["spec"]["profile"].get("sha256"),"runtime_refs":crate::runtime::profile_runtime_refs(&child["spec"]["profile"])}));
        }
        if let Some(review) = self.work_review(id)? {
            detail["reviewed_work"] = review;
        }
        detail["family"] = json!({"root":root,"parent":self.job_parent(id)?,"authority":"presentation_and_workflow_membership","execution_unchanged":true,"total":total,"complete":total<=200,"members":related,"summary":self.job_group_summary(&root)?});
        Ok(detail)
    }
    // A browsing group is not a new execution. Aggregate physical receipts once;
    // workflow wrappers retain their original state and never add execution time.
    pub(crate) fn job_group_summary(&self, root: &str) -> Result<Value> {
        let members = rows(
            &self.db,
            &format!("WITH RECURSIVE {JOB_LINKS_CTE},
                family(id) AS (SELECT ? UNION SELECT l.id FROM job_links l JOIN family f ON l.parent=f.id)
                SELECT j.id,j.state,j.created,j.attempt,(SELECT count(*) FROM family) members,
                    COALESCE(
                        CASE WHEN json_type(j.spec,'$.presentation') IS NULL
                               OR json_type(j.spec,'$.presentation')='object'
                             THEN o.presentation -> '$.label' END,
                        j.spec -> '$.presentation.label',j.spec -> '$.label',j.spec -> '$.kind'
                    ) AS label,
                    j.spec -> '$._consolidation_sources' AS sources
                FROM family f JOIN jobs j ON j.id=f.id
                LEFT JOIN research_overlays o ON o.kind='job' AND o.id=j.id
                ORDER BY j.id LIMIT 201"),
            &[&root],
        )?;
        if members.is_empty() || members[0]["members"].as_u64().unwrap_or(0) <= 1 {
            return Ok(Value::Null);
        }
        let mut intervals = vec![];
        let mut open = vec![];
        let mut states = std::collections::BTreeMap::<String, usize>::new();
        let mut latest = Value::Null;
        let mut latest_time = f64::NEG_INFINITY;
        let mut unknown = false;
        for member in members.iter().take(200) {
            let id = member["id"].as_str().unwrap();
            if self.system_job(id)? {
                continue;
            }
            let state = JobState::parse(member["state"].as_str().unwrap_or(""))?.as_str();
            let attempts = self.attempt_receipts(id, None, false)?;
            let timing = self.combined_execution_intervals(
                id,
                member["attempt"].as_str(),
                &member["sources"]
                    .as_str()
                    .map(serde_json::from_str)
                    .transpose()?
                    .unwrap_or(Value::Null),
                &attempts,
            )?;
            *states.entry(state.into()).or_default() += 1;
            let mut started: Option<f64> = None;
            let mut ended: Option<f64> = None;
            let mut observed: Option<f64> = None;
            for i in &timing {
                let Some(a) = i["start"].as_f64() else {
                    continue;
                };
                started = Some(started.map_or(a, |v| v.min(a)));
                observed = Some(observed.map_or(a, |v| v.max(a)));
                if let Some(b) = i["end"].as_f64() {
                    intervals.push((a, b));
                    ended = Some(ended.map_or(b, |v| v.max(b)));
                    observed = Some(observed.unwrap().max(b));
                } else if matches!(state, "running" | "preparing") {
                    open.push(json!({"start":a,"end":null}));
                } else {
                    unknown = true;
                    open.push(json!({"start":a,"end":null,"unknown_exit":true}));
                }
            }
            let time = observed.unwrap_or_else(|| member["created"].as_f64().unwrap_or(0.));
            if time > latest_time {
                latest_time = time;
                let label = member["label"]
                    .as_str()
                    .map(serde_json::from_str)
                    .transpose()?
                    .unwrap_or(Value::Null);
                latest =
                    json!({"id":id,"label":label,"state":state,"started":started,"ended":ended});
            }
        }
        if states.is_empty() {
            return Ok(Value::Null);
        }
        let mut ranges: Vec<Value> = union_intervals(&intervals)?
            .iter()
            .map(|(a, b)| json!({"start":a,"end":b}))
            .collect();
        ranges.extend(open);
        let first = ranges
            .iter()
            .filter_map(|v| v["start"].as_f64())
            .min_by(f64::total_cmp);
        let last = ranges
            .iter()
            .filter_map(|v| v["end"].as_f64())
            .max_by(f64::total_cmp);
        let active = [
            "running",
            "processing",
            "preparing",
            "ready",
            "queued",
            "blocked",
        ]
        .into_iter()
        .find(|s| states.get(*s).copied().unwrap_or(0) > 0);
        Ok(
            json!({"root":root,"complete":members.len()<=200,"member_count":members[0]["members"],"execution_count":states.values().sum::<usize>(),"states":states,"active_state":active,"first_started":first,"last_ended":if active.is_some()||unknown{None}else{last},"last_activity":latest_time,"latest_job":latest,"execution_intervals":ranges,"unknown_time":unknown,"execution_unchanged":true}),
        )
    }
    pub fn consolidation_target(&self, id: &str) -> Result<Option<String>> {
        // Every detail in this request sees the same authority transaction.
        // Only consolidated source Jobs occupy the map. Writer reads stay live.
        if self.query_snapshot {
            if self.consolidation_targets.get().is_none() {
                let mut stmt = self.db.prepare(&format!("{CONSOLIDATION_CTE} SELECT r.source, min(r.target) FROM consolidation_roots r JOIN jobs j ON j.id=r.source WHERE j.state='complete' AND r.source_attempt IS j.attempt GROUP BY r.source"))?;
                let targets = stmt
                    .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?
                    .collect::<rusqlite::Result<_>>()?;
                let _ = self.consolidation_targets.set(targets);
            }
            return Ok(self
                .consolidation_targets
                .get()
                .and_then(|map| map.get(id))
                .cloned());
        }
        Ok(self.db.query_row(&format!("{CONSOLIDATION_CTE} SELECT r.target FROM consolidation_roots r JOIN jobs original ON original.id=r.source WHERE original.id=? AND original.state='complete' AND r.source_attempt IS original.attempt ORDER BY r.target LIMIT 1"),[id],|r|r.get(0)).optional()?)
    }
    fn job_annotations(&self, id: &str) -> Result<Vec<Value>> {
        Ok(rows(
            &self.db,
            "SELECT payload FROM job_annotations WHERE job=? ORDER BY id",
            &[&id],
        )?
        .iter()
        .map(|r| serde_json::from_str(r["payload"].as_str().unwrap_or("{}")))
        .collect::<std::result::Result<_, _>>()?)
    }
    pub fn job_detail(&self, id: &str) -> Result<Value> {
        let workflow = rows(&self.db, "SELECT * FROM job_workflows WHERE id=?", &[&id])?
            .into_iter()
            .next();
        if let Some(workflow) = workflow {
            let request: Value =
                serde_json::from_str(workflow["request"].as_str().unwrap_or("{}"))?;
            let research: bool = self.db.query_row(
                "SELECT EXISTS(SELECT 1 FROM research_jobs WHERE id=?)",
                [&id],
                |r| r.get(0),
            )?;
            let mut nodes = vec![];
            let mut intervals = vec![];
            let mut open_intervals = vec![];
            let mut states = vec![];
            let mut outputs = serde_json::Map::new();
            let mut errors = vec![];
            let output_nodes = encode(&json!(request["outputs"]
                .as_object()
                .into_iter()
                .flat_map(|outputs| outputs.values())
                .filter_map(|output| output["node"].as_str())
                .collect::<std::collections::BTreeSet<_>>()))?;
            for n in rows(
                &self.db,
                "SELECT m.node,m.label,m.job,u.phase,j.id record,j.state,j.attempt,
                    j.spec -> '$.kind' profile,j.spec -> '$._consolidation_sources' sources,
                    CASE WHEN j.state IN ('failed','result_failed')
                           OR m.node IN (SELECT value FROM json_each(?))
                         THEN j.result END result
                 FROM execution_memberships m
                 LEFT JOIN jobs j ON j.id=m.job
                 LEFT JOIN execution_units u ON u.id=m.job
                 WHERE m.root=? ORDER BY m.rowid",
                &[&output_nodes, &id],
            )? {
                let child = n["job"].as_str().unwrap_or("");
                require(n["record"].is_string(), "job", "Job not found", 404)?;
                let state = JobState::parse(n["state"].as_str().unwrap_or(""))?;
                let attempt = n["attempt"].as_str();
                let sources = n["sources"]
                    .as_str()
                    .map(serde_json::from_str)
                    .transpose()?
                    .unwrap_or(Value::Null);
                let result: Option<Value> =
                    n["result"].as_str().map(serde_json::from_str).transpose()?;
                let profile: Option<Value> = n["profile"]
                    .as_str()
                    .map(serde_json::from_str)
                    .transpose()?;
                let attempts = self.attempt_receipts(child, None, !research)?;
                let timing =
                    self.combined_execution_intervals(child, attempt, &sources, &attempts)?;
                let phase = n["phase"].as_str();
                states.push(if research && state == JobState::Running {
                    match phase {
                        Some("prepare") => JobState::Preparing,
                        Some("finalize") => JobState::Processing,
                        _ => state,
                    }
                } else {
                    state
                });
                intervals.extend(
                    timing
                        .iter()
                        .filter_map(|i| Some((i["start"].as_f64()?, i["end"].as_f64()?))),
                );
                open_intervals.extend(
                    timing
                        .into_iter()
                        .filter(|i| i["start"].is_number() && i["end"].is_null()),
                );
                if matches!(state, JobState::Failed | JobState::ResultFailed) {
                    errors.push(json!({"job":child,"attempt":attempt,"result":result}));
                }
                nodes.push(json!({"id":n["node"],"job":child,"label":n["label"],"state":state.as_str(),"status":state.public(),"attempt":attempt,"attempts":attempts,"profile":profile}));
                for (alias, ref_) in request["outputs"].as_object().into_iter().flatten() {
                    if ref_["node"] == n["node"] {
                        if let Some(output) = result
                            .as_ref()
                            .and_then(|r| r["entities"].as_array())
                            .and_then(|e| e.iter().find(|e| e["id"] == ref_["entity"]))
                        {
                            outputs.insert(alias.clone(), output.clone());
                        }
                    }
                }
            }
            let managed = request["plan_revision"].is_number();
            let state = if managed && workflow["state"] == "failed" {
                JobState::Failed
            } else if managed && workflow["state"] == "cancelled" {
                JobState::Cancelled
            } else if managed && workflow["state"] == "complete"
                || !managed && states.iter().all(|s| *s == JobState::Complete)
            {
                JobState::Complete
            } else if states.contains(&JobState::Running) {
                JobState::Running
            } else if states.iter().any(|s| matches!(s, JobState::Processing)) {
                JobState::Processing
            } else if states.contains(&JobState::ResultFailed) {
                JobState::ResultFailed
            } else if states.contains(&JobState::Preparing) {
                JobState::Preparing
            } else if states.contains(&JobState::Failed) || states.contains(&JobState::Interrupted)
            {
                JobState::Failed
            } else if states.contains(&JobState::Paused) {
                JobState::Paused
            } else if managed && states.iter().all(|s| *s == JobState::Complete) {
                JobState::Blocked
            } else if states.iter().all(|s| s.terminal()) {
                JobState::Cancelled
            } else {
                JobState::Queued
            };
            let mut execution_intervals: Vec<_> = union_intervals(&intervals)?
                .iter()
                .map(|(a, b)| json!({"start":a,"end":b}))
                .collect();
            execution_intervals.extend(open_intervals);
            let mut presentation = request.get("presentation").cloned().unwrap_or(Value::Null);
            if presentation.is_null() {
                presentation = json!({"scope":"research","role":"main"});
            }
            if let Some(overlay) = self
                .db
                .query_row(
                    "SELECT presentation FROM research_overlays WHERE kind='job' AND id=?",
                    [id],
                    |r| r.get::<_, String>(0),
                )
                .optional()?
            {
                presentation.as_object_mut().unwrap().extend(
                    serde_json::from_str::<Value>(&overlay)?
                        .as_object()
                        .unwrap()
                        .clone(),
                );
            }
            let mut result = json!({"artifact_ready":state==JobState::Complete && (!managed || !outputs.is_empty()),"outputs":outputs});
            if managed {
                result["receipts"] = request["receipts"].clone();
            }
            let mut detail = json!({"id":id,"workflow":true,"owner":workflow["owner"],"notify":workflow["notify"],"created":workflow["created"],"state":state.as_str(),"status":state.public(),"spec":request,"executions":nodes,"execution_intervals":execution_intervals,"result":result,"errors":errors,"presentation":presentation,"scenario_ref":request["scenario_ref"]});
            if research {
                detail["next_action"] = Value::Null;
                if state == JobState::Blocked
                    && request["held"] != true
                    && request["cancel_requested"] != true
                    && request["plan"]["sealed"] == false
                {
                    let complete = nodes
                        .iter()
                        .filter(|node| node["state"] == "complete")
                        .filter_map(|node| node["id"].as_str())
                        .collect::<std::collections::BTreeSet<_>>();
                    let open = request["plan"]["units"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter(|slot| {
                            slot["execution"].is_null()
                                && slot["depends_on"]
                                    .as_array()
                                    .into_iter()
                                    .flatten()
                                    .all(|name| {
                                        name.as_str().is_some_and(|name| complete.contains(name))
                                    })
                        })
                        .filter_map(|slot| slot["id"].as_str())
                        .collect::<Vec<_>>();
                    if !open.is_empty() {
                        detail["next_action"] = json!({"kind":"bind_plan_slot","slots":open,
                            "plan_revision":request["plan_revision"]});
                    }
                }
                if state == JobState::Paused {
                    detail["next_action"] = json!({"kind":"resume_checkpoint"});
                }
                detail["entry_type"] = json!("job");
                detail["units"] = json!(self.unit_members(id)?);
                let fields = detail.as_object_mut().unwrap();
                fields.remove("executions");
                fields.remove("workflow");
                let spec = fields.get_mut("spec").unwrap().as_object_mut().unwrap();
                for key in ["outcome", "outputs"] {
                    let Some(value) = spec.get_mut(key) else {
                        continue;
                    };
                    if key == "outcome" {
                        for deliverable in
                            value["deliverables"].as_array_mut().into_iter().flatten()
                        {
                            unit_source(&mut deliverable["from"]);
                        }
                    } else {
                        for source in value
                            .as_object_mut()
                            .into_iter()
                            .flat_map(|outputs| outputs.values_mut())
                        {
                            unit_source(source);
                        }
                    }
                }
                if let Some(plan) = spec.get_mut("plan") {
                    for slot in plan["units"].as_array_mut().into_iter().flatten() {
                        if let Some(inputs) = slot
                            .pointer_mut("/execution/params")
                            .and_then(Value::as_object_mut)
                        {
                            for value in inputs.values_mut() {
                                if value["entity"].is_string() {
                                    unit_source(value);
                                }
                            }
                        }
                    }
                }
                for error in detail["errors"].as_array_mut().into_iter().flatten() {
                    if let Some(unit) = error.as_object_mut().unwrap().remove("job") {
                        error["unit"] = unit;
                    }
                }
            }
            let annotations = self.job_annotations(id)?;
            if !annotations.is_empty() {
                detail["annotations"] = json!(annotations);
            }
            return self.decorate_owner(
                "job",
                id,
                workflow["owner"].as_str().unwrap_or(""),
                detail,
            );
        }
        if let Some(record) = self.imported_job(id)? {
            return Ok(record);
        }
        self.record_detail(&jobs::load(&self.db, id)?)
    }
    pub fn record_detail(&self, row: &Record) -> Result<Value> {
        self.record_detail_for_attempt(row, None)
    }
    pub(crate) fn history_job_detail(&self, id: &str) -> Result<Value> {
        let row = jobs::load(&self.db, id)?;
        let mut presentation = row.spec["presentation"].clone();
        if !presentation.is_object() {
            presentation = json!({"scope":if row.spec["kind"]=="cpu.smoke"{"operations"}else{"research"},
                "role":if row.spec["kind"]=="cpu.smoke"{"test"}else{"main"}});
        }
        if let Some(overlay) = self
            .db
            .query_row(
                "SELECT presentation FROM research_overlays WHERE kind='job' AND id=?",
                [id],
                |r| r.get::<_, String>(0),
            )
            .optional()?
        {
            let overlay: serde_json::Map<String, Value> = serde_json::from_str(&overlay)?;
            presentation.as_object_mut().unwrap().extend(overlay);
        }
        let attempt = row.aggregate.fence.attempt.as_ref().map(|a| a.as_str());
        let attempts = self.attempt_receipts(id, None, false)?;
        let intervals = self.combined_execution_intervals(
            id,
            attempt,
            &row.spec["_consolidation_sources"],
            &attempts,
        )?;
        let (started, ended) = if row.spec["_consolidation_sources"].is_array() {
            let mut accepted = attempts.clone();
            for source in
                self.frozen_execution_sources(id, attempt, &row.spec["_consolidation_sources"])?
            {
                accepted.extend(self.attempt_receipts(
                    &source.job,
                    Some(source.attempt.as_ref().map_or("", |a| a.as_str())),
                    false,
                )?);
            }
            (
                accepted
                    .iter()
                    .filter_map(|a| a["started"].as_f64())
                    .min_by(f64::total_cmp),
                if accepted.iter().all(|a| a["ended"].is_number()) {
                    accepted
                        .iter()
                        .filter_map(|a| a["ended"].as_f64())
                        .max_by(f64::total_cmp)
                } else {
                    None
                },
            )
        } else {
            (
                attempts.first().and_then(|a| a["started"].as_f64()),
                attempts.last().and_then(|a| a["ended"].as_f64()),
            )
        };
        self.decorate_owner("job", id, &row.owner, json!({"id":id,"owner":row.owner,
            "state":row.aggregate.state.as_str(),"status":row.aggregate.state.public(),"attempt":attempt,
            "created":row.created,"spec":row.spec,"result":row.result,"presentation":presentation,
            "category":row.spec["category"],"execution_mode":row.spec["execution_mode"],"scenario_ref":row.spec["scenario_ref"],
            "attempt_count":attempts.len(),"execution_intervals":intervals,
            "work_timeline":{"started":started,"ended":ended}}))
    }
    fn recovery_detail(&self, id: &str) -> Result<Option<Value>> {
        Ok(rows(
            &self.db,
            "SELECT CASE WHEN state IN ('waiting','claimed') AND deadline<=? THEN 'deferred'
                         ELSE state END AS state,rounds,agent,deadline,hard_deadline,reason,updated
             FROM recovery WHERE job=?",
            &[&now(), &id],
        )?
        .into_iter()
        .next())
    }
    fn current_attempt_folder(&self, row: &Record) -> Option<std::path::PathBuf> {
        let attempt = row.aggregate.fence.attempt.as_ref()?;
        let (root, _) = crate::storage::store(
            &self.config,
            &self.bulk,
            row.spec["output_storage"].as_str().unwrap_or("data/0"),
            row.spec["_output_storage_id"].as_str(),
        )
        .ok()?;
        Some(
            root.join("runs")
                .join(row.aggregate.id.as_str())
                .join(attempt.as_str()),
        )
    }

    fn attempt_receipts(
        &self,
        id: &str,
        selected: Option<&str>,
        include_results: bool,
    ) -> Result<Vec<Value>> {
        // The accepted start can explicitly be NULL. Preserve it instead of
        // falling back to the reserved timestamp in that case.
        let (fields, result_join) = if include_results {
            (
                "a.*,a.started reserved_at,r.result,",
                "LEFT JOIN attempt_results r ON r.job=a.job AND r.attempt=a.id",
            )
        } else {
            ("a.id,a.ended,", "")
        };
        let mut attempts = rows(&self.db, &format!(
            "SELECT {fields} CASE WHEN s.attempt IS NOT NULL THEN s.accepted ELSE a.started END started
             FROM attempts a LEFT JOIN rust_attempt_starts s ON s.attempt=a.id {result_join}
             WHERE a.job=? AND (? IS NULL OR a.id=?) ORDER BY a.started,a.id"),
            &[&id, &selected, &selected])?;
        if include_results {
            for a in &mut attempts {
                if let Some(r) = a["result"].as_str() {
                    a["result"] = serde_json::from_str(r)?;
                }
            }
        }
        Ok(attempts)
    }

    fn stage_receipts(
        &self,
        id: &str,
        selected: Option<&str>,
        include_verification: bool,
    ) -> Result<Vec<Value>> {
        let (fields, stages) = if include_verification {
            ("s.*,(SELECT json_extract(e.evidence,'$.input_verification') FROM rust_effects e
                WHERE e.job=s.job AND e.attempt=s.attempt AND e.stage=s.stage ORDER BY e.created DESC LIMIT 1)
                input_verification", "")
        } else {
            (
                "s.attempt,s.stage,s.started,s.ended",
                "AND s.stage IN ('prepare','run')",
            )
        };
        let mut receipts = rows(
            &self.db,
            &format!(
            "SELECT {fields} FROM stage_runs s WHERE job=? AND (? IS NULL OR attempt=?) {stages}
             ORDER BY started,stage"),
            &[&id, &selected, &selected],
        )?;
        if include_verification {
            for stage in &mut receipts {
                if let Some(verification) = stage["input_verification"].as_str() {
                    stage["input_verification"] = serde_json::from_str(verification)?;
                } else {
                    stage.as_object_mut().unwrap().remove("input_verification");
                }
            }
        }
        Ok(receipts)
    }

    // Follow the exact saved Attempt across nested consolidations. Both full
    // details and dashboard summaries use this traversal and the same receipts.
    fn frozen_execution_sources(
        &self,
        id: &str,
        attempt: Option<&str>,
        sources: &Value,
    ) -> Result<Vec<FrozenExecution>> {
        let Some(sources) = sources.as_array() else {
            return Ok(Vec::new());
        };
        let mut pending = std::collections::VecDeque::from(sources.clone());
        let mut visited =
            std::collections::BTreeSet::from([(id.to_owned(), attempt.map(str::to_owned))]);
        let mut records = Vec::new();
        while let Some(pin) = pending.pop_front() {
            let Some(id) = pin["job"].as_str() else {
                continue;
            };
            let attempt = pin["attempt"].as_str();
            if !visited.insert((id.to_owned(), attempt.map(str::to_owned))) {
                continue;
            }
            let record = rows(
                &self.db,
                "SELECT created,spec -> '$._consolidation_sources' sources,
                        COALESCE(spec -> '$.presentation.label',spec -> '$.kind') label
                 FROM jobs WHERE id=?",
                &[&id],
            )?
            .into_iter()
            .next()
            .ok_or_else(|| Error::new("job", "Job not found", 404))?;
            let parents: Option<Value> = record["sources"]
                .as_str()
                .map(serde_json::from_str)
                .transpose()?;
            pending.extend(
                parents
                    .as_ref()
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                    .cloned(),
            );
            records.push(FrozenExecution {
                job: id.to_owned(),
                attempt: attempt.map(loom_domain::AttemptId::new).transpose()?,
                created: record["created"].as_f64().unwrap_or(0.),
                label: record["label"]
                    .as_str()
                    .map(serde_json::from_str)
                    .transpose()?
                    .unwrap_or(Value::Null),
            });
        }
        Ok(records)
    }

    fn combined_execution_intervals(
        &self,
        id: &str,
        attempt: Option<&str>,
        sources: &Value,
        attempts: &[Value],
    ) -> Result<Vec<Value>> {
        let mut timing = execution_intervals(attempts, &self.stage_receipts(id, None, false)?)?;
        for source in self.frozen_execution_sources(id, attempt, sources)? {
            // An unrecorded pin selects no receipt, never the source's current Attempt.
            let selected = Some(source.attempt.as_ref().map_or("", |a| a.as_str()));
            timing.extend(execution_intervals(
                &self.attempt_receipts(&source.job, selected, false)?,
                &self.stage_receipts(&source.job, selected, false)?,
            )?);
        }
        Ok(timing)
    }

    fn record_detail_for_attempt(&self, row: &Record, selected: Option<&str>) -> Result<Value> {
        let id = row.aggregate.id.as_str();
        let mut spec = row.spec.clone();
        for k in [
            "_requested_presentation",
            "_requested_dependencies",
            "_output_storage_id",
            "_consolidation_sources",
        ] {
            spec.as_object_mut().unwrap().remove(k);
        }
        let attempts = self.attempt_receipts(id, selected, true)?;
        let stages = self.stage_receipts(id, selected, true)?;
        let timing = execution_intervals(&attempts, &stages)?;
        let recovery = self.recovery_detail(id)?;
        let scheduling = self.readiness(row)?;
        let waiting_reason = failure_queue_reason(row.aggregate.state, recovery.as_ref())
            .or_else(|| scheduling.reason());
        let mut presentation=spec.get("presentation").cloned().unwrap_or_else(||json!({"scope":if spec["kind"]=="cpu.smoke"{"operations"}else{"research"},"role":if spec["kind"]=="cpu.smoke"{"test"}else{"main"}}));
        if let Some(overlay) = self
            .db
            .query_row(
                "SELECT presentation FROM research_overlays WHERE kind='job' AND id=?",
                [id],
                |r| r.get::<_, String>(0),
            )
            .optional()?
        {
            if let (Some(target), Some(source)) = (
                presentation.as_object_mut(),
                serde_json::from_str::<Value>(&overlay)?.as_object(),
            ) {
                target.extend(source.clone());
            }
        }
        let mut result = row.result.clone();
        let mut previous = Value::Null;
        if matches!(
            row.aggregate.state,
            JobState::Queued | JobState::Preparing | JobState::Ready | JobState::Running
        ) {
            previous = result.take().unwrap_or(Value::Null);
        }
        let internal_steps =
            crate::progress::read(self.current_attempt_folder(row).as_deref(), &row.spec);
        let queue_history = rows(
            &self.db,
            "SELECT actor,action,recorded,reason FROM queue_history WHERE job=? ORDER BY seq",
            &[&id],
        )?;
        let mut details = json!({"id":id,"submitter":row.submitter,"owner":row.owner,"notify":row.notify,"state":row.aggregate.state.as_str(),"status":row.aggregate.state.public(),"attempt":row.aggregate.fence.attempt.as_ref().map(|a|a.as_str()),"created":row.created,"spec":spec,"result":result,"previous_result":previous,"attempts":attempts,"stages":stages,"execution_intervals":timing,"recovery":recovery,"presentation":presentation,"category":row.spec.get("category").unwrap_or(&json!("other")),"execution_mode":row.spec["execution_mode"],"scenario_ref":row.spec["scenario_ref"],"scheduling":{"eligible":waiting_reason.is_none(),"waiting_reason":waiting_reason,"dependency_failed":scheduling.dependency_failed},"cancel":row.aggregate.cancel_requested,"queue_history":queue_history,"internal_steps":internal_steps});
        if row.spec["profile"]["runtime"]["checkpoint_pause"] == true {
            details["checkpoint_pause"] = rows(
                &self.db,
                "SELECT attempt,state,requested,reason,resume_attempt FROM unit_pauses
                 WHERE job=? AND (? IS NULL OR attempt=?) ORDER BY requested DESC LIMIT 1",
                &[&id, &selected, &selected],
            )?
            .into_iter()
            .next()
            .unwrap_or(Value::Null);
        }
        if let Some(attempt) = selected {
            details["troubleshooting"] = json!(crate::diagnostics::execution_issues(
                &self.db,
                id,
                Some(attempt)
            )?);
        } else if matches!(
            row.aggregate.state,
            JobState::Failed | JobState::Interrupted | JobState::ResultFailed
        ) {
            details["troubleshooting"] =
                json!(crate::diagnostics::execution_issues(&self.db, id, None)?);
        }

        details["execution_membership"] = rows(
            &self.db,
            "SELECT root,node FROM execution_memberships WHERE job=?",
            &[&id],
        )?
        .into_iter()
        .next()
        .unwrap_or(Value::Null);
        details["unit"] = self.unit_summary(id)?.unwrap_or(Value::Null);
        if details["unit"].is_object() {
            details["entry_type"] = json!("unit");
            details
                .as_object_mut()
                .unwrap()
                .remove("execution_membership");
            if let Some(presentation) = details["presentation"].as_object_mut() {
                presentation.remove("parent_job");
            }
        }
        details = self.decorate_owner("job", id, &row.owner, details)?;
        let annotations = self.job_annotations(id)?;
        if !annotations.is_empty() {
            details["annotations"] = json!(annotations);
        }
        details["consolidation"] = json!({"consolidated_into":self.consolidation_target(id)?,"sources":row.spec["_consolidation_sources"].as_array().into_iter().flatten().map(|s|json!({"job":s["job"],"attempt":s["attempt"]})).collect::<Vec<_>>()});
        if selected.is_none() && row.spec["_consolidation_sources"].is_array() {
            let mut executions = vec![];
            let mut timeline_executions = vec![];
            for source in self.frozen_execution_sources(
                id,
                row.aggregate.fence.attempt.as_ref().map(|a| a.as_str()),
                &row.spec["_consolidation_sources"],
            )? {
                let id = &source.job;
                let attempt = source.attempt.as_ref().map(|a| a.as_str());
                let selected = Some(attempt.unwrap_or(""));
                let attempts = self.attempt_receipts(id, selected, true)?;
                let stages = self.stage_receipts(id, selected, true)?;
                let timing = execution_intervals(&attempts, &stages)?;
                let label = &source.label;
                if attempts.is_empty() {
                    timeline_executions.push(json!({"job":id,"attempt":attempt,"role":"source","label":label,"state":"unrecorded","started":null,"ended":null}));
                }
                for a in &attempts {
                    timeline_executions.push(json!({"job":id,"attempt":a["id"],"role":"source","label":label,"state":a["state"],"started":a["started"],"ended":a["ended"]}));
                }
                executions.push(json!({"job":id,"attempt":attempt,"label":label,"attempts":attempts,"stages":stages,"state":"complete","execution_intervals":timing,"created":source.created,"source":"preserved execution"}));
            }
            for a in details["attempts"].as_array().into_iter().flatten() {
                timeline_executions.push(json!({"job":id,"attempt":a["id"],"role":"continuation","label":details["presentation"].get("label").unwrap_or(&details["spec"]["kind"]),"state":a["state"],"started":a["started"],"ended":a["ended"]}));
            }
            let mut seen = std::collections::BTreeSet::new();
            timeline_executions
                .retain(|e| seen.insert((e["job"].to_string(), e["attempt"].to_string())));
            let work_started = timeline_executions
                .iter()
                .filter_map(|e| e["started"].as_f64())
                .min_by(f64::total_cmp);
            let work_ended = if timeline_executions.iter().all(|e| e["ended"].is_number()) {
                timeline_executions
                    .iter()
                    .filter_map(|e| e["ended"].as_f64())
                    .max_by(f64::total_cmp)
            } else {
                None
            };
            details["work_timeline"] = json!({"authority":"frozen_attempt_receipts","queued":row.created,"started":work_started,"ended":work_ended,"executions":timeline_executions});
            let mut all_intervals = details["execution_intervals"]
                .as_array()
                .cloned()
                .unwrap_or_default();
            for source in &executions {
                all_intervals.extend(
                    source["execution_intervals"]
                        .as_array()
                        .cloned()
                        .unwrap_or_default(),
                );
            }
            let started = all_intervals
                .iter()
                .filter_map(|i| i["start"].as_f64())
                .min_by(f64::total_cmp);
            let ended = if all_intervals.iter().all(|i| i["end"].is_number()) {
                all_intervals
                    .iter()
                    .filter_map(|i| i["end"].as_f64())
                    .max_by(f64::total_cmp)
            } else {
                None
            };
            let queued = executions
                .iter()
                .filter_map(|e| e["created"].as_f64())
                .fold(row.created, f64::min);
            details["work_timeline"]["queued"] = json!(queued);
            details["timeline"] = json!({"authority":"frozen_source_execution","queued":queued,"started":started,"ended":ended,"executions":executions});
            details["execution_intervals"] = json!(all_intervals);
            if details["internal_steps"].is_null() {
                details["internal_steps"] = json!({"schema":"loom-job-steps/v1","status":"preserved_execution","authority":"frozen source execution receipts","steps":timeline_executions.iter().map(|e|json!({"id":format!("{}-{}",e["job"].as_str().unwrap_or(""),e["attempt"].as_str().unwrap_or("unrecorded")),"label":e["label"],"state":if e["role"]=="source" && e["started"].is_number(){json!("reused")}else if e["state"]=="complete"{json!("completed")}else{e["state"].clone()},"source_job":e["job"],"source_attempt":e["attempt"]})).collect::<Vec<_>>()});
            }
            for step in details["internal_steps"]["steps"]
                .as_array_mut()
                .into_iter()
                .flatten()
            {
                if let Some(execution) = timeline_executions.iter().find(|e| {
                    e["job"] == step["source_job"] && e["attempt"] == step["source_attempt"]
                }) {
                    step["source_execution"] = execution.clone();
                }
            }
            details["source_executions"] = json!(executions);
        }
        Ok(details)
    }
    pub fn job_list(&self, args: &Value) -> Result<Value> {
        let offset = args["offset"].as_i64().unwrap_or(0).max(0);
        let limit = args["limit"].as_i64().unwrap_or(250).clamp(1, 1000);
        let view = args["view"].as_str().unwrap_or("all");
        let category = args["category"].as_str();
        let mode = args["execution_mode"].as_str();
        let consolidated = args["include_consolidated"] == true;
        // Expand each completed Job's frozen sources before looking up the exact source Job.
        // Materialize the set once for all candidate rows.
        let identities = rows(
            &self.db,
            "WITH folded AS MATERIALIZED (
                SELECT DISTINCT json_extract(c.value,'$.job') id
                FROM jobs j
                CROSS JOIN json_each(j.spec,'$._consolidation_sources') c
                CROSS JOIN jobs original ON original.id=json_extract(c.value,'$.job')
                WHERE j.state='complete' AND json_extract(j.result,'$.artifact_ready')=1
                    AND original.state='complete' AND original.attempt IS json_extract(c.value,'$.attempt')
            ), candidates AS (
                SELECT j.id,j.created,CASE WHEN o.presentation IS NULL THEN j.spec ELSE
                    json_patch(j.spec,json_object('presentation',json_patch(COALESCE(json_extract(j.spec,'$.presentation'),'{}'),o.presentation)))
                    END spec,0 workflow
                FROM jobs j LEFT JOIN research_overlays o ON o.kind='job' AND o.id=j.id
                WHERE NOT EXISTS(SELECT 1 FROM execution_units u WHERE u.id=j.id)
                    AND (? OR NOT EXISTS(SELECT 1 FROM folded f WHERE f.id=j.id))
                UNION ALL
                SELECT w.id,w.created,CASE WHEN o.presentation IS NULL THEN w.request ELSE
                    json_patch(w.request,json_object('presentation',json_patch(COALESCE(json_extract(w.request,'$.presentation'),'{}'),o.presentation)))
                    END,1
                FROM job_workflows w LEFT JOIN research_overlays o ON o.kind='job' AND o.id=w.id
                WHERE EXISTS(SELECT 1 FROM research_jobs r WHERE r.id=w.id)
                    OR NOT EXISTS(SELECT 1 FROM execution_memberships n WHERE n.root=w.id)
                UNION ALL
                SELECT h.id,COALESCE(json_extract(h.body,'$.record.created'),json_extract(h.body,'$.entity.created'),json_extract(h.body,'$.entity.properties.created_at'),0),
                    COALESCE(json_extract(h.body,'$.record.spec'),json_extract(h.body,'$.entity.properties'),'{}'),2
                FROM history_records h
                WHERE h.rowid IN(SELECT max(rowid) FROM history_records WHERE kind='job_view' AND source IN ('queue','loom-ops') GROUP BY id)
                    AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.id=h.id)
                    AND NOT EXISTS(SELECT 1 FROM job_workflows w WHERE w.id=h.id)
            )
            SELECT id,workflow FROM candidates
            WHERE (?='all' OR COALESCE(json_extract(spec,'$.presentation.scope'),json_extract(spec,'$.scope'),
                CASE WHEN json_extract(spec,'$.kind')='cpu.smoke' THEN 'operations' ELSE 'research' END)=?)
                AND (? IS NULL OR COALESCE(json_extract(spec,'$.category'),'other')=?)
                AND (? IS NULL OR json_extract(spec,'$.execution_mode')=?)
            ORDER BY created DESC,id LIMIT ? OFFSET ?",
            &[&consolidated, &view, &view, &category, &category, &mode, &mode, &limit, &offset],
        )?;
        let mut items = vec![];
        for identity in identities {
            let id = identity["id"].as_str().unwrap_or("");
            if identity["workflow"] != 0 {
                items.push(self.job_detail(id)?);
                continue;
            }
            let mut item=rows(&self.db,"SELECT id,state,owner,submitter,created,attempt,queue_order,queue_held,spec FROM jobs WHERE id=?",&[&id])?.remove(0);
            let spec: Value = serde_json::from_str(item["spec"].as_str().unwrap_or("{}"))?;
            item.as_object_mut().unwrap().remove("spec");
            let overlay: Option<String> = self
                .db
                .query_row(
                    "SELECT presentation FROM research_overlays WHERE kind='job' AND id=?",
                    [id],
                    |r| r.get(0),
                )
                .optional()?;
            let mut presentation=spec.get("presentation").filter(|p|p.is_object()).cloned().unwrap_or(json!({"scope":if spec["kind"]=="cpu.smoke"{"operations"}else{"research"},"role":if spec["kind"]=="cpu.smoke"{"test"}else{"main"}}));
            if let Some(overlay) = overlay {
                presentation.as_object_mut().unwrap().extend(
                    serde_json::from_str::<Value>(&overlay)?
                        .as_object()
                        .unwrap()
                        .clone(),
                );
            }
            presentation["visible"] = json!(
                presentation["scope"] == "research"
                    && presentation["role"] == "main"
                    && !presentation["parent_job"].is_string()
            );
            item["consolidated_into"] = json!(self.consolidation_target(id)?);
            item["presentation"] = presentation;
            item["category"] = spec.get("category").cloned().unwrap_or(json!("other"));
            item["execution_mode"] = spec["execution_mode"].clone();
            item["scenario_ref"] = spec["scenario_ref"].clone();
            item["status"] = json!(JobState::parse(item["state"].as_str().unwrap_or(""))?.public());
            item["recovery"] = self.recovery_detail(id)?.unwrap_or(Value::Null);
            let owner = item["owner"].as_str().unwrap_or("").to_string();
            items.push(self.decorate_owner("job", id, &owner, item)?);
        }
        Ok(json!(items))
    }
    pub(crate) fn work_review(&self, id: &str) -> Result<Option<Value>> {
        Ok(rows(
            &self.db,
            "SELECT entry_type,job_id,visible,reason FROM reviewed_work WHERE id=?",
            &[&id],
        )?
        .into_iter()
        .next())
    }
    pub(crate) fn unit_summary(&self, id: &str) -> Result<Option<Value>> {
        Ok(rows(
            &self.db,
            "SELECT id,job_id,name,label,phase FROM execution_units WHERE id=?",
            &[&id],
        )?
        .into_iter()
        .next())
    }

    fn unit_members(&self, job: &str) -> Result<Vec<Value>> {
        let mut result = Vec::new();
        for mut unit in rows(
            &self.db,
            "SELECT u.id,u.job_id,u.name,u.label,u.phase,j.state,j.attempt,
             json_object('profile',j.spec -> '$.kind','depends_on',j.spec -> '$.depends_on',
                         'gpu_access',j.spec -> '$.gpu_access') AS execution,
             CASE WHEN r.state IN ('waiting','claimed') AND r.deadline<=? THEN 'deferred'
                  ELSE r.state END AS recovery_state,
             r.reason AS recovery_reason
             FROM execution_units u JOIN jobs j ON j.id=u.id LEFT JOIN recovery r ON r.job=u.id
             WHERE u.job_id=? ORDER BY u.rowid",
            &[&now(), &job],
        )? {
            let state = JobState::parse(unit["state"].as_str().unwrap())?;
            let execution: serde_json::Map<String, Value> = serde_json::from_str(
                unit.as_object_mut()
                    .unwrap()
                    .remove("execution")
                    .unwrap()
                    .as_str()
                    .unwrap(),
            )?;
            unit["status"] = json!(state.public());
            unit.as_object_mut().unwrap().extend(execution);
            result.push(unit);
        }
        Ok(result)
    }
    fn queue_unit_detail(&self, row: &Record) -> Result<Value> {
        let id = row.aggregate.id.as_str();
        let attempt = row.aggregate.fence.attempt.as_ref().map(|a| a.as_str());
        let stages = rows(
            &self.db,
            "SELECT attempt,stage,started,state FROM stage_runs
            WHERE job=? AND attempt=? AND stage='run'",
            &[&id, &attempt],
        )?;
        let progress =
            crate::progress::read(self.current_attempt_folder(row).as_deref(), &row.spec);
        let mut value = json!({"attempt":attempt,"stages":stages,"internal_steps":progress,"recovery":self.recovery_detail(id)?});
        if row.spec["profile"]["runtime"]["checkpoint_pause"] == true {
            value["checkpoint_pause"] = rows(
                &self.db,
                "SELECT attempt,state,requested,reason,resume_attempt
                FROM unit_pauses WHERE job=? ORDER BY requested DESC LIMIT 1",
                &[&id],
            )?
            .into_iter()
            .next()
            .unwrap_or(Value::Null);
        }
        Ok(value)
    }

    pub fn queue(&self) -> Result<Value> {
        let mut queue = self.queue_snapshot(true, false)?;
        project_queue_types(&mut queue);
        Ok(queue)
    }
    pub(crate) fn queue_snapshot(
        &self,
        include_group_receipts: bool,
        compact: bool,
    ) -> Result<Value> {
        let mut entries = vec![];
        let mut attention = vec![];
        let mut position = 0;
        for row in rows(&self.db,"SELECT j.id,n.root FROM jobs j
            LEFT JOIN execution_memberships n ON n.job=j.id
            LEFT JOIN job_workflows p ON p.id=n.root AND json_type(p.request,'$.plan_revision')='integer'
            LEFT JOIN recovery r ON r.job=j.id
            WHERE j.state IN ('queued','blocked','preparing','ready','running','paused','processing')
               OR (j.state IN ('failed','interrupted','result_failed')
                   AND (p.id IS NULL OR p.state NOT IN ('complete','cancelled','failed'))
                   AND (r.state IN ('waiting','claimed','pending','executing')
                     OR (r.state='deferred' AND p.id IS NOT NULL)
                     OR (j.state='result_failed' AND (r.state IS NULL OR r.state='deferred'))))
            ORDER BY COALESCE(j.queue_order,j.created),j.id",&[])? {
            let id = row["id"].as_str().unwrap_or("");
            let record = jobs::load(&self.db, id)?;
            let ready = self.readiness(&record)?;
            let parent = &row["root"];
            let (stage, lane) = record.stage_and_lane();
            let state = record.aggregate.state;
            let waiting = matches!(state, JobState::Queued | JobState::Ready | JobState::Blocked);
            let unit = self.unit_summary(id)?;
            let detail = unit.as_ref().map(|_| if compact {
                self.queue_unit_detail(&record)
            } else { self.record_detail(&record) }).transpose()?;
            let recovery = if let Some(detail) = &detail {
                detail.get("recovery").filter(|v| v.is_object()).cloned()
            } else if matches!(state, JobState::Failed | JobState::Interrupted | JobState::ResultFailed) {
                self.recovery_detail(id)?
            } else {
                None
            };
            let recovery_reason = failure_queue_reason(state, recovery.as_ref());
            let waiting_reason = recovery_reason.or_else(|| ready.reason());
            let eligible = waiting && waiting_reason.is_none();
            let mut entry = json!({
                "id":id,"state":record.aggregate.state.as_str(),"status":record.aggregate.state.public(),
                "owner":record.owner,"lane":lane,"category":record.spec["category"],"execution_mode":record.spec["execution_mode"],
                "label":record.spec["presentation"].get("label").unwrap_or(&record.spec["kind"]),
                "stage":stage,
                "workflow":parent,"scheduling":{"eligible":eligible,"waiting_reason":waiting_reason,"dependency_failed":ready.dependency_failed}
            });
            if let Some((unit, detail)) = unit.zip(detail) {
                entry["job_id"] = unit["job_id"].clone();
                entry["unit"] = unit;
                entry["entry_type"] = json!("unit");
                entry["gpu_access"] = record.spec["gpu_access"].clone();
                if record.aggregate.state == JobState::Running
                    && !detail["stages"].as_array().into_iter().flatten().any(|stage| {
                        stage["stage"] == "run" && stage["attempt"] == detail["attempt"]
                            && stage["started"].is_number()
                    })
                {
                    entry["operation_phase"] = json!("starting");
                }
                if let Some(pause) = detail.get("checkpoint_pause") {
                    entry["attempt"] = detail["attempt"].clone();
                    entry["checkpoint_pause"] = pause.clone();
                    let started = detail["stages"].as_array().into_iter().flatten().any(|stage| {
                        stage["stage"] == "run" && stage["attempt"] == detail["attempt"] && stage["state"] == "running"
                    });
                    entry["can_checkpoint_pause"] = json!(record.aggregate.state == JobState::Running
                        && !record.aggregate.cancel_requested && started && pause["state"] != "requested");
                    entry["can_resume_checkpoint"] = json!(record.aggregate.state == JobState::Paused
                        && !record.aggregate.cancel_requested);
                }
                entry.as_object_mut().unwrap().remove("workflow");
                entry["progress"] = detail["internal_steps"].clone();
                if let Some(recovery) = &recovery {
                    entry["recovery"] = json!({"state":recovery["state"],"rounds":recovery["rounds"]});
                }
                if record.aggregate.state == JobState::Running {
                    if let (Some(attempt), Some(folder)) = (
                        record.aggregate.fence.attempt.as_ref(),
                        self.current_attempt_folder(&record),
                    ) {
                        if let Some(forecast) =
                            crate::progress::forecast(&folder, id, attempt.as_str(), now())
                        {
                            entry["forecast"] = forecast;
                        } else if record.spec["profile"]["progress_reporting"] == true {
                            entry["forecast"] = json!({"status":"unavailable","reason":"no_usable_sample"});
                        }
                    }
                }
            }
            entry["position"] = if waiting {
                position += 1;
                json!(position)
            } else {
                Value::Null
            };
            entry["held"] = json!(ready.held);
            entry["local_hold"] = json!(ready.local_hold);
            entry["workflow_hold"] = json!(ready.workflow_hold);
            entry["reason"] = json!(
                if entry["state"] == "running" || entry["state"] == "preparing" {
                    "executing"
                } else if entry["state"] == "processing" {
                    "finalizing"
                } else if let Some(reason) = recovery_reason {
                    reason
                } else {
                    match ready.reason() {
                        Some("operator_paused") => "queue_paused",
                        Some("lane_busy") => "resource_busy",
                        Some("backoff") => "retry_delay",
                        Some("recovery_reserved") => "recovery_waiting",
                        Some(reason) => reason,
                        None => "ready",
                    }
                }
            );
            entry["eligible"] = json!(eligible);
            entry["can_reorder"] = json!(waiting);
            let holdable = waiting || record.aggregate.state == JobState::Preparing;
            entry["can_hold"] = json!(holdable && !ready.local_hold);
            entry["can_resume"] = json!(holdable && ready.local_hold);
            entry["presentation"] = record
                .spec
                .get("presentation")
                .cloned()
                .unwrap_or(json!({}));
            if matches!(recovery_reason, Some("recovery_deferred" | "recovery_required")) {
                entry["attempt"] = json!(record.aggregate.fence.attempt.as_ref().map(|a| a.as_str()));
                attention.push(entry);
            } else {
                entries.push(entry);
            }
        }
        let paused=self.db.query_row("SELECT paused,reason,recorded FROM dispatch_control WHERE id=1",[],|r|Ok(json!({"paused":r.get::<_,i64>(0)?!=0,"reason":r.get::<_,Option<String>>(1)?,"recorded":r.get::<_,Option<f64>>(2)?})))?;
        let mut logical = vec![];
        // Managed terminal roots carry authoritative state. An unmanaged workflow
        // enters the live queue only while it has a live physical member.
        let active_roots: std::collections::BTreeSet<_> = entries
            .iter()
            .filter_map(|entry| {
                entry["job_id"]
                    .as_str()
                    .or_else(|| entry["workflow"].as_str())
            })
            .collect();
        for row in rows(&self.db, "SELECT id FROM job_workflows w WHERE (? OR EXISTS(SELECT 1 FROM research_jobs r WHERE r.id=w.id) OR NOT EXISTS(SELECT 1 FROM execution_memberships n WHERE n.root=w.id)) AND CASE WHEN json_type(request,'$.plan_revision') IN ('integer','real') THEN state NOT IN ('complete','cancelled','failed') ELSE id IN (SELECT value FROM json_each(?)) END",
            &[&include_group_receipts, &encode(&json!(active_roots))?])? {
            let mut d = self.job_detail(row["id"].as_str().unwrap_or(""))?;
            let children: Vec<_> = entries
                .iter()
                .filter(|e| e["job_id"] == d["id"] || e["workflow"] == d["id"])
                .collect();
            if children.is_empty() && attention.iter().any(|e| {
                e["job_id"] == d["id"] || e["workflow"] == d["id"]
            }) {
                continue;
            }
            if children.is_empty() && !d["spec"]["plan_revision"].is_number() {
                continue;
            }
            d["reason"] = match d["state"].as_str() {
                Some("running" | "preparing") => json!("executing"),
                Some("processing") => json!("finalizing"),
                Some("failed" | "interrupted" | "result_failed") if d["entry_type"] == "job" => {
                    json!("unit_failed")
                }
                Some("failed" | "interrupted" | "result_failed") => json!("recovery_required"),
                _ => children
                    .iter()
                    .find(|e| e["eligible"] == true)
                    .or_else(|| children.iter().find(|e| e["position"].is_number()))
                    .map(|e| e["reason"].clone())
                    .unwrap_or_else(|| {
                        if d["spec"]["held"] == true {
                            json!("held")
                        } else if d["spec"]["plan"]["sealed"] == false {
                            let slots = d["spec"]["plan"]["units"].as_array().into_iter().flatten();
                            let runtime_slot = slots
                                .filter(|s| s.get("execution").is_none())
                                .any(|s| s["requires"].as_array().is_some_and(|a| !a.is_empty()));
                            if runtime_slot {
                                json!("awaiting_runtime_binding")
                            } else {
                                json!("awaiting_plan")
                            }
                        } else {
                            json!("awaiting_deliverables")
                        }
                    }),
            };
            if d["spec"]["plan_revision"].is_number() && d["spec"]["cancel_requested"] != true {
                d["held"] = json!(d["spec"]["held"] == true);
                d["can_hold"] = json!(d["spec"]["held"] != true);
                d["can_resume"] = json!(d["spec"]["held"] == true);
            }
            d["position"] = children
                .iter()
                .filter_map(|e| e["position"].as_i64())
                .min()
                .map(|n| json!(n))
                .unwrap_or(Value::Null);
            if !matches!(d["state"].as_str(), Some("complete" | "cancelled")) {
                logical.push(d);
            }
        }
        for entry in &mut entries {
            if entry["entry_type"].is_null() {
                let id = entry["id"].as_str().unwrap_or("");
                if let Some(review) = self.work_review(id)? {
                    entry["entry_type"] = review["entry_type"].clone();
                    entry["job_id"] = review["job_id"].clone();
                    if review["entry_type"] == "unit" {
                        entry["unit"] = json!({"job_id":review["job_id"],"label":entry["label"]});
                    }
                }
            }
        }
        Ok(
            json!({"entries":entries,"logical_entries":logical,"attention_entries":attention,"dispatch":paused,"queue_policy":{"preemption":false,"purpose_filters":"history only"}}),
        )
    }
    pub fn event_action(&mut self, actor: &Actor, action: &str, args: Value) -> Result<Value> {
        match action {
            "list" => {
                let after = args["after"].as_i64().unwrap_or(0);
                let kind = args["kind"].as_str().unwrap_or("errors");
                let mut events=rows(&self.db,"SELECT e.*,d.state delivery_state,d.receipt,d.version FROM events e LEFT JOIN delivery d ON d.event=e.seq WHERE target=? AND seq>? AND ack=0 AND (?!='errors' OR code IN ('failed','interrupted','result_failed')) ORDER BY seq LIMIT 100",&[&actor.id,&after,&kind])?;
                if kind == "errors" {
                    events.retain(|e| {
                        matches!(
                            e["code"].as_str(),
                            Some("failed" | "interrupted" | "result_failed")
                        )
                    });
                }
                Ok(json!(events))
            }
            "ack" => {
                let seq = args["seq"]
                    .as_i64()
                    .ok_or_else(|| Error::input("Event sequence required"))?;
                let changed = self.db.execute(
                    "UPDATE events SET ack=1 WHERE seq=? AND target=?",
                    params![seq, actor.id],
                )?;
                require(changed == 1, "event", "Event outside recipient grant", 403)?;
                Ok(json!({"seq":seq,"acked":true}))
            }
            _ => Err(Error::input("Unknown event action")),
        }
    }
    pub fn system_action(&self, actor: &Actor, action: &str, args: Value) -> Result<Value> {
        match action {
            "status" => {
                let mut status = self.status()?;
                status["principal"] = actor.public();
                status["onboarding"] = crate::onboarding::identity();
                status["data_stores"] = self.data_stores();
                Ok(status)
            }
            "describe" => {
                if let Some(group) = args["group"].as_str() {
                    if let Some(action) = args["action"].as_str() {
                        crate::onboarding::describe(actor, group, action)
                    } else {
                        let reference = crate::onboarding::reference(actor)?;
                        reference["groups"]
                            .as_array()
                            .unwrap()
                            .iter()
                            .find(|g| g["name"] == group)
                            .cloned()
                            .ok_or_else(|| Error::input("Group unavailable"))
                    }
                } else {
                    crate::onboarding::reference(actor)
                }
            }
            "guide" => crate::onboarding::read(&args),
            "contract" => Ok(serde_json::from_str(include_str!(
                "../../../contracts/job-contract.json"
            ))?),
            "users" => Ok(json!(rows(
                &self.db,
                "SELECT id,provider,login,display_name FROM user_profiles ORDER BY display_name,id",
                &[]
            )?)),
            "ssh" => {
                let configured = self
                    .config
                    .extra
                    .get("ssh_info")
                    .and_then(Value::as_str)
                    .map(std::path::PathBuf::from)
                    .or_else(|| std::env::var_os("LOOM_SSH_INFO").map(Into::into))
                    .unwrap_or_else(|| "/etc/loom/ssh-info/connections.json".into());
                if !configured.exists() {
                    return Ok(json!({"state":"not_configured"}));
                }
                let info: Value = serde_json::from_slice(&std::fs::read(&configured)?)?;
                let mut machine = std::fs::read(configured.with_file_name("machine.json"))
                    .ok()
                    .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
                    .filter(Value::is_object)
                    .unwrap_or(json!({}));
                machine.as_object_mut().unwrap().extend(
                    info.get(&actor.id)
                        .cloned()
                        .unwrap_or(json!({"state":"not_enabled"}))
                        .as_object()
                        .ok_or_else(|| Error::input("Invalid SSH descriptor"))?
                        .clone(),
                );
                Ok(machine)
            }
            "docker" => self.docker_observation(),
            "updates" | "check_updates" => {
                if action == "check_updates" && !self.read_only {
                    crate::storage::atomic(
                        &self.local.join("release-check-request.json"),
                        &serde_json::to_vec(&json!({"requested_at":now()}))?,
                        0o600,
                    )?;
                }
                let path = self.local.join("release-status.json");
                if path.exists() {
                    let status: Value = serde_json::from_slice(&std::fs::read(path)?)?;
                    if action == "check_updates" {
                        Ok(
                            json!({"accepted":!self.read_only&&status["enabled"]==true,"reason":if self.read_only{"read_only"}else if status["enabled"]==true{"queued"}else{"disabled"},"updates":status}),
                        )
                    } else {
                        Ok(status)
                    }
                } else {
                    Ok(json!({"status":"not_checked","automatic_deployment":false}))
                }
            }
            _ => Err(Error::input("Unknown system action")),
        }
    }
    fn data_stores(&self) -> Value {
        let mut stores = self.config.data_stores.clone();
        stores.insert(
            "data/0".into(),
            json!({"storage_id":self.config.storage_id,"mode":"rw"}),
        );
        json!(stores)
    }
    pub fn curate_research(&mut self, actor: &Actor, args: Value) -> Result<Value> {
        let changes = args["changes"]
            .as_array()
            .ok_or_else(|| Error::input("Changes required"))?;
        let key = args["key"]
            .as_str()
            .ok_or_else(|| Error::input("Key required"))?;
        let catalog = self.dashboard_catalog()?;
        let known: std::collections::BTreeSet<(String, String)> = catalog["entities"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| {
                (
                    (if e.get("loom_registry").is_some() {
                        "entity"
                    } else if e["kind"] == "execution_profile" {
                        "profile"
                    } else {
                        e["kind"].as_str().unwrap_or("")
                    })
                    .to_string(),
                    e["id"].as_str().unwrap_or("").to_string(),
                )
            })
            .collect();
        let mut proposed: std::collections::BTreeMap<(String, String), Value> = catalog["entities"]
            .as_array()
            .unwrap()
            .iter()
            .map(|e| {
                (
                    (
                        e["kind"].as_str().unwrap_or("").to_string(),
                        e["id"].as_str().unwrap_or("").to_string(),
                    ),
                    e["presentation"].clone(),
                )
            })
            .collect();
        let mut seen = std::collections::BTreeSet::new();
        for change in changes {
            let key = (
                change["kind"].as_str().unwrap_or("").to_string(),
                change["id"].as_str().unwrap_or("").to_string(),
            );
            require(
                known.contains(&key) && seen.insert(key.clone()),
                "presentation",
                "Unknown or repeated research identity",
                400,
            )?;
            if key.0 == "job" {
                if change["presentation"]["parent_job"].is_string() {
                    let typed: bool = self.db.query_row(
                        "SELECT EXISTS(SELECT 1 FROM research_jobs WHERE id=?1 UNION ALL SELECT 1 FROM execution_units WHERE id=?1)", [&key.1], |r| r.get(0)
                    )?;
                    require(
                        !typed,
                        "execution_model",
                        "Use Unit membership or an exact dependency",
                        400,
                    )?;
                }
                if let Some(root) = self
                    .db
                    .query_row(
                        "SELECT root FROM execution_memberships WHERE job=?",
                        [&key.1],
                        |r| r.get::<_, String>(0),
                    )
                    .optional()?
                {
                    require(
                        change["presentation"]
                            .get("parent_job")
                            .is_none_or(|p| p == &json!(root)),
                        "presentation",
                        "Workflow execution membership cannot be changed by presentation",
                        400,
                    )?;
                }
            }
            let current = proposed.entry(key).or_insert_with(|| json!({}));
            current.as_object_mut().unwrap().extend(
                change["presentation"]
                    .as_object()
                    .ok_or_else(|| Error::input("Presentation object required"))?
                    .clone(),
            );
        }
        for ((kind, id), presentation) in &proposed {
            let mut cursor = presentation["parent_job"].as_str();
            let mut visited = std::collections::BTreeSet::new();
            if kind == "job" {
                visited.insert(id.as_str());
            }
            while let Some(parent) = cursor {
                require(
                    known.contains(&("job".into(), parent.into())) && visited.insert(parent),
                    "presentation",
                    "Invalid or cyclic parent Job binding",
                    400,
                )?;
                cursor = proposed
                    .get(&("job".into(), parent.into()))
                    .and_then(|v| v["parent_job"].as_str());
            }
        }
        let tx = self.transaction()?;
        if let Some(r) = replay(&tx, actor, key, "research.curate", &args)? {
            return Ok(r);
        }
        active(&tx)?;
        for change in changes {
            let kind = change["kind"]
                .as_str()
                .ok_or_else(|| Error::input("Kind required"))?;
            let id = change["id"]
                .as_str()
                .ok_or_else(|| Error::input("ID required"))?;

            if let Some(parent) = change["presentation"]["parent_job"].as_str() {
                require(parent != id, "presentation", "Cannot reference self", 400)?;
                let exists:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM jobs WHERE id=? UNION SELECT 1 FROM job_workflows WHERE id=?)",params![parent,parent],|r|r.get(0))?;
                require(exists, "presentation", "Unknown parent reference", 400)?;
            }
            if args["dry_run"] == false {
                let mut overlay: Value = tx
                    .query_row(
                        "SELECT presentation FROM research_overlays WHERE kind=? AND id=?",
                        params![kind, id],
                        |r| r.get::<_, String>(0),
                    )
                    .optional()?
                    .map(|s| serde_json::from_str(&s))
                    .transpose()?
                    .unwrap_or(json!({}));
                overlay
                    .as_object_mut()
                    .unwrap()
                    .extend(change["presentation"].as_object().unwrap().clone());
                tx.execute("INSERT INTO research_overlays VALUES(?,?,?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET presentation=excluded.presentation,actor=excluded.actor,reason=excluded.reason,updated=excluded.updated",params![kind,id,encode(&overlay)?,actor.id,args["reason"].as_str(),now()])?;
            }
        }
        let result =
            json!({"dry_run":args["dry_run"]!=false,"changes":changes,"execution_unchanged":true});
        if args["dry_run"] == false {
            receipt(&tx, actor, key, "research.curate", &args, &result)?;
        }
        tx.commit()?;
        Ok(result)
    }
    pub fn assign_job_owner(&mut self, actor: &Actor, args: Value) -> Result<Value> {
        let id = args["id"]
            .as_str()
            .ok_or_else(|| Error::input("Job ID required"))?;
        let owner = args["owner"]
            .as_str()
            .ok_or_else(|| Error::input("Owner required"))?;
        let detail = self.job_detail(id)?;
        let fallback = detail
            .get("recorded_owner")
            .unwrap_or(&detail["owner"])
            .as_str()
            .unwrap_or("")
            .to_string();
        self.assign_responsibility(actor, "job", id, owner, &fallback)
    }
    pub(crate) fn require_log_attempt(&self, job: &str, attempt: &str) -> Result<()> {
        require(
            self.db.query_row(
                "SELECT EXISTS(SELECT 1 FROM attempts WHERE job=? AND id=?)",
                params![job, attempt],
                |r| r.get::<_, bool>(0),
            )?,
            "attempt",
            "Attempt outside Job",
            403,
        )
    }
    pub fn job_logs(&self, args: Value) -> Result<Value> {
        let row = jobs::load(
            &self.db,
            args["id"]
                .as_str()
                .ok_or_else(|| Error::input("Job ID required"))?,
        )?;
        let attempt = args["attempt"]
            .as_str()
            .or(row.aggregate.fence.attempt.as_ref().map(|a| a.as_str()))
            .ok_or_else(|| Error::input("Attempt required"))?;
        self.require_log_attempt(row.aggregate.id.as_str(), attempt)?;
        crate::log_index::legacy_guard(self, row.aggregate.id.as_str(), attempt)?;
        if let Some(value) = &self.live_logs {
            return value.clone();
        }
        let (base, _) = crate::storage::store(
            &self.config,
            &self.bulk,
            row.spec["output_storage"].as_str().unwrap_or("data/0"),
            row.spec["_output_storage_id"].as_str(),
        )?;
        let path = crate::storage::relative(
            &base,
            &format!("runs/{}/{attempt}/worker.log", row.aggregate.id),
        )?;
        use std::io::{Read, Seek, SeekFrom};
        use std::os::unix::fs::OpenOptionsExt;
        let file = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path);
        let mut file = match file {
            Ok(file) => file,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                return Ok(
                    json!({"available":false,"offset":args["offset"],"next_offset":args["offset"],"text":""}),
                )
            }
            Err(error) => return Err(error.into()),
        };
        require(
            file.metadata()?.is_file(),
            "logs",
            "Regular log file required",
            400,
        )?;
        let total = file.metadata()?.len();
        let offset = args["offset"].as_u64().unwrap_or(0).min(total);
        let limit = args["limit"].as_u64().unwrap_or(65536).min(65536);
        file.seek(SeekFrom::Start(offset))?;
        let mut content = vec![];
        file.take(limit).read_to_end(&mut content)?;
        let end = offset + content.len() as u64;
        Ok(
            json!({"available":true,"id":row.aggregate.id.as_str(),"attempt":attempt,"offset":offset,"next_offset":end,"text":String::from_utf8_lossy(&content),"eof":end==total,"total_bytes":total}),
        )
    }
}
pub fn guide(id: Option<&str>) -> Result<Value> {
    crate::onboarding::read(&id.map(|id| json!({"id":id})).unwrap_or(json!({})))
}
impl Application {
    pub fn record_delivery(&mut self, actor: &Actor, args: Value) -> Result<Value> {
        actor.require("events")?;
        contracts::validate(
            &json!({"type":"object","properties":{"event":{"type":"integer"},"state":{"type":"string"},"receipt":{"type":"string","minLength":1,"maxLength":512},"version":{"type":"integer","minimum":0}},"required":["event","state","receipt","version"],"additionalProperties":false}),
            &args,
        )?;
        let event = args["event"].as_i64().unwrap();
        let version = args["version"].as_i64().unwrap();
        let state = args["state"].as_str().unwrap();
        let receipt = args["receipt"].as_str().unwrap();
        let tx = self.transaction()?;
        active(&tx)?;
        require(
            tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM events WHERE seq=? AND target=?)",
                params![event, actor.id],
                |r| r.get(0),
            )?,
            "recipient",
            "Event outside recipient grant",
            403,
        )?;
        tx.execute(
            "INSERT OR IGNORE INTO delivery(event,state) VALUES(?,'queued')",
            [event],
        )?;
        if let Some((prior_state, prior_receipt)) = tx
            .query_row(
                "SELECT state,receipt FROM delivery_history WHERE event=? AND version=?",
                params![event, version + 1],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
            )
            .optional()?
        {
            require(
                prior_state == state && prior_receipt == receipt,
                "delivery",
                "Delivery version conflict",
                409,
            )?;
            return Ok(json!({"event":event,"state":state,"version":version+1}));
        }
        let (previous, current): (String, i64) = tx.query_row(
            "SELECT state,version FROM delivery WHERE event=?",
            [event],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        let valid = match previous.as_str() {
            "queued" | "send_failed" => matches!(state, "sent" | "send_failed"),
            "sent" => state == "native_input",
            "native_input" => state == "claimed",
            "claimed" | "progress" => matches!(state, "progress" | "completed"),
            _ => false,
        };
        require(
            current == version && valid,
            "delivery",
            "Invalid delivery transition",
            409,
        )?;
        tx.execute(
            "UPDATE delivery SET state=?,receipt=?,version=version+1 WHERE event=? AND version=?",
            params![state, receipt, event, version],
        )?;
        tx.execute(
            "INSERT INTO delivery_history VALUES(?,?,?,?,?)",
            params![event, version + 1, state, receipt, now()],
        )?;
        tx.commit()?;
        Ok(json!({"event":event,"state":state,"version":version+1}))
    }
}

/// Capability projection never grants mutation authority.
fn execution_intervals(attempts: &[Value], stages: &[Value]) -> Result<Vec<Value>> {
    let mut intervals = vec![];
    let mut open_intervals = vec![];
    for s in stages {
        if !matches!(s["stage"].as_str(), Some("run" | "prepare")) {
            continue;
        }
        if let Some(start) = s["started"].as_f64() {
            if s["ended"].is_null() {
                open_intervals.push(json!({"start":start,"end":null,"stage":s["stage"],"count_runtime":true,"authority":"stage_receipt"}));
            }
        }
        if let (Some(a), Some(b)) = (s["started"].as_f64(), s["ended"].as_f64()) {
            intervals.push((a, b));
        }
    }
    for a in attempts {
        if !stages.iter().any(|s| {
            s["attempt"] == a["id"] && matches!(s["stage"].as_str(), Some("run" | "prepare"))
        }) {
            if let Some(start) = a["started"].as_f64() {
                if let Some(end) = a["ended"].as_f64() {
                    intervals.push((start, end));
                } else {
                    open_intervals.push(json!({"start":start,"end":null,"count_runtime":true,"may_include_waiting":true,"authority":"attempt_receipt"}));
                }
            }
        }
    }
    let mut timing: Vec<_> = union_intervals(&intervals)?
        .iter()
        .map(|(a, b)| json!({"start":a,"end":b}))
        .collect();
    timing.extend(open_intervals);
    Ok(timing)
}

pub fn queue_permissions(value: &mut Value, write: bool) {
    if !write {
        match value {
            Value::Object(fields) => {
                for (name, value) in fields {
                    if [
                        "can_reorder",
                        "can_hold",
                        "can_resume",
                        "can_checkpoint_pause",
                        "can_resume_checkpoint",
                    ]
                    .contains(&name.as_str())
                    {
                        *value = json!(false)
                    } else {
                        queue_permissions(value, write)
                    }
                }
            }
            Value::Array(items) => {
                for item in items {
                    queue_permissions(item, write)
                }
            }
            _ => {}
        }
    }
}

fn unit_source(source: &mut Value) {
    if let Some(fields) = source.as_object_mut() {
        if let Some(unit) = fields.remove("node") {
            fields.insert("unit".into(), unit);
        }
    }
}

fn failure_queue_reason(state: JobState, recovery: Option<&Value>) -> Option<&'static str> {
    if !matches!(
        state,
        JobState::Failed | JobState::Interrupted | JobState::ResultFailed
    ) {
        return None;
    }
    Some(match recovery.and_then(|row| row["state"].as_str()) {
        Some("waiting") => "recovery_waiting",
        Some("claimed" | "executing") => "recovery_claimed",
        Some("pending") => "retry_delay",
        Some("deferred") => "recovery_deferred",
        Some("exhausted") => "recovery_exhausted",
        Some("closed") => "recovery_closed",
        _ => "recovery_required",
    })
}

pub(crate) fn project_queue_types(queue: &mut Value) {
    queue["job_entries"] = json!(queue["logical_entries"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|entry| entry["entry_type"] == "job"
            || entry["executions"].as_array().is_some_and(Vec::is_empty))
        .chain(
            queue["entries"]
                .as_array()
                .into_iter()
                .flatten()
                .filter(|entry| entry["entry_type"] != "unit")
        )
        .cloned()
        .collect::<Vec<_>>());
    queue["unit_entries"] = json!(queue["entries"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|entry| entry["entry_type"] == "unit")
        .cloned()
        .collect::<Vec<_>>());
}
