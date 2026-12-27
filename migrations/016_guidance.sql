-- Additive, disabled-by-default guidance and private human review.
-- Native arrays provide exact semantic search without requiring an extension.
-- Install pgvector separately to select its exact cosine operator at runtime.
create table guidance_releases (
 id uuid primary key default gen_random_uuid(), name text not null unique,
 embedding_model text not null, dimensions integer not null check(dimensions between 1 and 4096),
 approved boolean not null default false, evaluation jsonb not null default '{}',
 created_at timestamptz not null default now()
);
create table guidance_control (
 id boolean primary key default true check(id), mode text not null default 'off' check(mode in ('off','shadow','human_review')),
 active_release uuid references guidance_releases(id), epoch bigint not null default 0,
 fallback_messages jsonb not null default '{}', urgent_messages jsonb not null default '{}',
 policy_approved boolean not null default false, policy_record jsonb not null default '{}',
 release_approval jsonb not null default '{}', updated_at timestamptz not null default now()
);
insert into guidance_control(id) values(true);
create table guidance_documents (
 id uuid primary key default gen_random_uuid(), release_id uuid not null references guidance_releases(id),
 title text not null, source_url text not null, checksum text not null check(checksum ~ '^[0-9a-f]{64}$'),
 language text not null check(language in ('am','en')), role text not null check(role in ('clinical','programme','implementation')),
 jurisdiction text not null check(jurisdiction in ('ET','global')), approved boolean not null default false,
 revoked boolean not null default false, expires_at timestamptz not null,
 metadata jsonb not null, unique(release_id,checksum)
);
create table guidance_chunks (
 id uuid primary key default gen_random_uuid(), document_id uuid not null references guidance_documents(id),
 section text not null, pdf_page integer not null check(pdf_page>0), printed_page text,
 content text not null check(length(content) between 1 and 12000),
 embedding double precision[] not null,
 lexical tsvector generated always as
 (setweight(to_tsvector('english',section),'A') || setweight(to_tsvector('english',content),'B')) stored
);
create index guidance_lexical on guidance_chunks using gin(lexical);
create index guidance_chunk_document on guidance_chunks(document_id);
create table guidance_requests (
 id uuid primary key default gen_random_uuid(), user_id uuid not null references users(id),
 question text not null check(length(question) between 1 and 4000), language text not null check(language in ('am','en')),
 submission_key text not null, request_hash text not null, check_in_id uuid,
 review_connection_id uuid references care_connections(id), consented_at timestamptz, consent_revoked_at timestamptz,
 status text not null default 'processing' check(status in ('processing','fallback','answered','failed')),
 reason text not null default 'processing', version integer not null default 0,
 attempt integer not null default 1 check(attempt between 1 and 5),
 review_status text not null default 'not_requested' check(review_status in ('not_requested','pending','in_review','resolved','cancelled')),
 reviewer_id uuid references users(id), reviewed_at timestamptz,
 answer text, citations jsonb not null default '[]', feedback boolean,
 created_at timestamptz not null default now(), attempted_at timestamptz not null default now(), completed_at timestamptz,
 unique(user_id,submission_key), unique(id,user_id),
 foreign key(check_in_id,user_id) references check_ins(id,user_id),
 check((review_connection_id is null)=(consented_at is null)),
 check(status<>'answered' or (answer is not null and reviewed_at is not null))
);
create index guidance_review_queue on guidance_requests(review_status,created_at,id);
create table guidance_drafts (
 request_id uuid primary key, user_id uuid not null, attempt integer not null,
 release_id uuid references guidance_releases(id), control_epoch bigint not null,
 draft jsonb not null, created_at timestamptz not null default now(),
 foreign key(request_id,user_id) references guidance_requests(id,user_id)
);
create table guidance_events (
 id uuid primary key default gen_random_uuid(), user_id uuid references users(id),
 request_id uuid references guidance_requests(id), actor_id uuid references users(id),
 action text not null, operator_role text not null default current_user,
 details jsonb not null default '{}', created_at timestamptz not null default now()
);
create trigger guidance_events_immutable before update or delete on guidance_events
 for each row execute function enat_privacy_audit_immutable();
alter table clinician_profiles add column guidance_reviewer boolean not null default false;

create function enat_guidance_can_review(p_id uuid) returns boolean
language sql stable security definer set search_path=pg_catalog,public as $$
 select exists(select 1 from public.guidance_requests q
 join public.care_connections c on c.id=q.review_connection_id and c.patient_id=q.user_id
 join public.clinician_profiles cp on cp.user_id=c.recipient_id and cp.active and cp.guidance_reviewer
 join public.users u on u.id=q.user_id and u.disabled_at is null
 where q.id=p_id and q.consented_at is not null and q.consent_revoked_at is null
 and c.relationship='clinician' and c.status='active' and c.recipient_id=public.enat_user_id())
$$;
create function enat_guidance_connection(p_id uuid) returns boolean
language sql stable security definer set search_path=pg_catalog,public as $$
 select exists(select 1 from public.care_connections c
 join public.clinician_profiles cp on cp.user_id=c.recipient_id and cp.active and cp.guidance_reviewer
 join public.users u on u.id=c.recipient_id and u.disabled_at is null
 where c.id=p_id and c.patient_id=public.enat_user_id() and c.relationship='clinician' and c.status='active'
)
$$;

do $$ declare t text; r text; begin
 if not exists(select 1 from pg_roles where rolname='enat_guidance_operator') then
  create role enat_guidance_operator nologin nosuperuser nobypassrls;
 end if;
 foreach t in array array['guidance_releases','guidance_control','guidance_documents','guidance_chunks','guidance_requests','guidance_drafts','guidance_events'] loop
  execute format('alter table %I enable row level security',t);
  execute format('revoke all on %I from public',t);
  foreach r in array array['anon','authenticated','service_role'] loop
   if exists(select 1 from pg_roles where rolname=r) then execute format('revoke all on %I from %I',t,r); end if;
  end loop;
 end loop;
 foreach t in array array['guidance_releases','guidance_control','guidance_documents','guidance_chunks'] loop
  execute format('grant select on %I to enat_app,enat_worker',t);
  execute format('create policy guidance_read on %I for select to enat_app,enat_worker using(public.enat_user_id() is not null)',t);
  execute format('grant select,insert,update on %I to enat_guidance_operator',t);
  execute format('create policy guidance_operator on %I to enat_guidance_operator using(true) with check(true)',t);
 end loop;
end $$;
grant usage on schema public to enat_guidance_operator;
grant select on guidance_requests to enat_app,enat_worker;
grant insert(id,user_id,question,language,submission_key,request_hash,check_in_id,review_connection_id,consented_at,review_status) on guidance_requests to enat_app;
grant update(attempt,version,status,reason,completed_at,attempted_at,consent_revoked_at,review_status,feedback) on guidance_requests to enat_app;
grant update(status,reason,version,completed_at) on guidance_requests to enat_worker;
create policy guidance_owner on guidance_requests to enat_app,enat_worker
 using(user_id=enat_user_id()) with check(user_id=enat_user_id());
grant select,insert,update on guidance_drafts to enat_worker;
create policy guidance_draft_worker on guidance_drafts to enat_worker
 using(user_id=enat_user_id()) with check(user_id=enat_user_id());
grant select,insert on guidance_events to enat_app,enat_worker;
create policy guidance_event_owner on guidance_events to enat_app,enat_worker
 using(user_id=enat_user_id()) with check(user_id=enat_user_id());
grant insert on guidance_events to enat_guidance_operator;
create policy guidance_event_operator on guidance_events for insert to enat_guidance_operator with check(user_id is null);

-- Id-only durable generation jobs. Patients cannot dispatch another identity.
grant insert on background_jobs to enat_app;
create policy guidance_job_insert on background_jobs for insert to enat_app
 with check(user_id=enat_user_id() and kind='guidance.generate' and payload ? 'request_id'
 and (payload - 'request_id' - 'attempt')='{}'::jsonb);

create function enat_guidance_pause() returns void language plpgsql security definer
set search_path=pg_catalog,public as $$ begin
 update public.guidance_control set mode='off',epoch=epoch+1,updated_at=now() where id;
 insert into public.guidance_events(user_id,action) values(null,'safety_pause');
end $$;

create function enat_guidance_review(p_id uuid,p_action text,p_version integer default null,p_answer text default null,p_citations jsonb default '[]')
returns jsonb language plpgsql security definer set search_path=pg_catalog,public as $$
declare q public.guidance_requests; d public.guidance_drafts; ctrl public.guidance_control;
begin
 select * into q from public.guidance_requests where id=p_id for update;
 perform 1 from public.care_connections where id=q.review_connection_id for share;
 perform 1 from public.clinician_profiles where user_id=public.enat_user_id() for share;
 if not public.enat_guidance_can_review(p_id) then return null; end if;
 if p_action not in ('read','claim','resolve','decline') then raise exception 'invalid action'; end if;
 if p_action<>'read' then
  if p_version is null or q.version<>p_version or q.review_status not in ('pending','in_review') then return '{"conflict":true}'; end if;
  if p_action='claim' then
   update public.guidance_requests set reviewer_id=public.enat_user_id(),review_status='in_review',version=version+1 where id=p_id returning * into q;
  else
   if q.reviewer_id is distinct from public.enat_user_id() or q.review_status<>'in_review' or q.status='processing' then return '{"conflict":true}'; end if;
   if p_action='resolve' then
    select * into ctrl from public.guidance_control where id for share;
    if ctrl.mode<>'human_review' or not ctrl.policy_approved or p_answer is null or length(trim(p_answer)) not between 1 and 4000
     or jsonb_typeof(p_citations)<>'array' or jsonb_array_length(p_citations) not between 1 and 5 then return '{"conflict":true}'; end if;
    -- Every citation must still be in the active, approved release. No invented URLs.
    if exists(select 1 from jsonb_array_elements(p_citations) e where not exists(
      select 1 from public.guidance_chunks ch join public.guidance_documents doc on doc.id=ch.document_id
      join public.guidance_releases rel on rel.id=doc.release_id
      where ch.id::text=e->>'chunk_id' and doc.release_id=ctrl.active_release and rel.approved
      and doc.approved and not doc.revoked and doc.expires_at>now() and doc.role='clinical')) then return '{"conflict":true}'; end if;
   end if;
   update public.guidance_requests set review_status='resolved',reviewed_at=now(),version=version+1,
    status=case when p_action='resolve' then 'answered' else 'fallback' end,
    reason=case when p_action='resolve' then 'clinician_reviewed' else 'review_declined' end,
    answer=case when p_action='resolve' then p_answer else null end,
    citations=case when p_action='resolve' then p_citations else '[]'::jsonb end
    where id=p_id returning * into q;
   insert into public.domain_outbox(user_id,event_type,aggregate_id,payload)
    values(q.user_id,'guidance.reviewed',q.id,'{}') on conflict do nothing;
  end if;
 end if;
 insert into public.guidance_events(user_id,request_id,actor_id,action) values(q.user_id,q.id,public.enat_user_id(),'review_'||p_action);
 select * into d from public.guidance_drafts where request_id=q.id;
 if d.attempt<>q.attempt then d:=null; end if;
 return jsonb_build_object('request',to_jsonb(q)-'request_hash'-'submission_key','draft',d.draft);
end $$;
create function enat_guidance_review_queue(p_limit integer,p_after uuid default null) returns jsonb
language plpgsql security definer set search_path=pg_catalog,public as $$
declare q record; result jsonb:='[]'; begin
 if p_limit not between 1 and 100 then return null; end if;
 for q in select id from public.guidance_requests where review_status in ('pending','in_review')
 and (p_after is null or id>p_after) and public.enat_guidance_can_review(id) order by id limit p_limit loop
  result:=result||jsonb_build_array(public.enat_guidance_review(q.id,'read'));
 end loop;
 return result;
end $$;

create function enat_guidance_notify(p_id uuid) returns void language plpgsql security definer
set search_path=pg_catalog,public as $$
declare q public.guidance_requests; recipient uuid; begin
 select * into q from public.guidance_requests where id=p_id and user_id=public.enat_user_id();
 if q.id is null or q.review_status<>'pending' or q.consent_revoked_at is not null then return; end if;
 select c.recipient_id into recipient from public.care_connections c
 join public.clinician_profiles cp on cp.user_id=c.recipient_id and cp.active and cp.guidance_reviewer
 join public.users u on u.id=c.recipient_id and u.disabled_at is null
 where c.id=q.review_connection_id and c.status='active' and c.relationship='clinician'
;
 if recipient is not null then
  insert into public.reminders(user_id,type,message,due_at,occurrence_key)
  values(recipient,'guidance.review','A care guidance request is ready for review.',now(),'guidance:'||q.id||':'||q.attempt) on conflict do nothing;
 end if;
end $$;

revoke all on function enat_guidance_can_review(uuid),enat_guidance_connection(uuid),enat_guidance_pause(),
 enat_guidance_review(uuid,text,integer,text,jsonb),enat_guidance_review_queue(integer,uuid),enat_guidance_notify(uuid) from public;
grant execute on function enat_guidance_connection(uuid),enat_guidance_review(uuid,text,integer,text,jsonb),enat_guidance_review_queue(integer,uuid) to enat_app;
grant execute on function enat_guidance_pause(),enat_guidance_notify(uuid) to enat_worker;
grant execute on function enat_guidance_connection(uuid) to enat_worker;
create function enat_guidance_locked_control() returns jsonb language plpgsql security definer
set search_path=pg_catalog,public as $$
declare result public.guidance_control; begin
 if public.enat_user_id() is null then return null; end if;
 select * into result from public.guidance_control where id for share;
 return to_jsonb(result);
end $$;
revoke all on function enat_guidance_locked_control() from public;
grant execute on function enat_guidance_locked_control() to enat_worker;
grant execute on function enat_take_rate(text,int,int),enat_acquire_provider(int),enat_release_provider(uuid) to enat_worker;

create function enat_guidance_stats() returns jsonb language sql stable security definer
set search_path=pg_catalog,public as $$
 select jsonb_build_object('enabled',case when c.mode='off' then 0 else 1 end,
  'recall_at_5',coalesce((r.evaluation->>'recall_at_5')::float,0),
  'review_pending',(select count(*) from public.guidance_requests where review_status in ('pending','in_review') and consent_revoked_at is null),
  'oldest_processing_seconds',coalesce((select extract(epoch from now()-min(attempted_at)) from public.guidance_requests where status='processing'),0),
  'safety_pause_timestamp',coalesce((select extract(epoch from max(created_at)) from public.guidance_events where action='safety_pause'),0))
 from public.guidance_control c left join public.guidance_releases r on r.id=c.active_release where c.id
$$;
revoke all on function enat_guidance_stats() from public;
grant execute on function enat_guidance_stats() to enat_worker;

-- Sealed releases are append-only; revocation can remove eligibility immediately.
create function enat_guidance_immutable() returns trigger language plpgsql security definer
set search_path=pg_catalog,public as $$
declare sealed boolean; begin
 if tg_table_name='guidance_chunks' then
  select r.approved into sealed from public.guidance_documents d join public.guidance_releases r on r.id=d.release_id
   where d.id=new.document_id;
  if tg_op='UPDATE' and exists(select 1 from public.guidance_documents d join public.guidance_releases r on r.id=d.release_id where d.id=old.document_id and r.approved) then sealed:=true; end if;
  if sealed then raise exception 'sealed release'; end if;
 elsif tg_table_name='guidance_documents' then
  select approved into sealed from public.guidance_releases where id=new.release_id;
  if tg_op='UPDATE' and exists(select 1 from public.guidance_releases where id=old.release_id and approved) then sealed:=true; end if;
  if sealed and (tg_op='INSERT' or (to_jsonb(new)-'revoked') is distinct from (to_jsonb(old)-'revoked')) then raise exception 'sealed release'; end if;
  if tg_op='UPDATE' and old.revoked and not new.revoked then raise exception 'revocation is permanent'; end if;
 elsif tg_table_name='guidance_releases' and old.approved then
  if (to_jsonb(new)-'evaluation') is distinct from (to_jsonb(old)-'evaluation') then raise exception 'sealed release'; end if;
 end if;
 return new;
end $$;
create trigger guidance_chunk_immutable before insert or update on guidance_chunks for each row execute function enat_guidance_immutable();
create trigger guidance_document_immutable before insert or update on guidance_documents for each row execute function enat_guidance_immutable();
create trigger guidance_release_immutable before update on guidance_releases for each row execute function enat_guidance_immutable();
revoke all on function enat_guidance_immutable() from public;

-- Correct client grants introduced by 013/015 without rewriting applied files.
revoke all on calendar_items from authenticated,service_role;
grant select,insert,update,delete on calendar_items to enat_app;
create policy calendar_backend_owner on calendar_items to enat_app using(user_id=enat_user_id()) with check(user_id=enat_user_id());

alter table privacy_events drop constraint privacy_events_resource_check;
alter table privacy_events add constraint privacy_events_resource_check check(resource in
 ('profile','supplements','appointments','appointment_events','check_ins','drafts','summaries','reminders','shares','requests','audit','care_connections','emergency_alerts','care_audit','guidance','guidance_audit'));
