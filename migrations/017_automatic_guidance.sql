-- Routine supported guidance may publish without individual clinical approval.
-- Existing deployments stay paused/review-only until an operator selects automatic.
alter table guidance_control drop constraint guidance_control_mode_check;
alter table guidance_control add constraint guidance_control_mode_check
 check(mode in ('off','shadow','human_review','automatic'));
alter table guidance_requests add column automated_at timestamptz;
do $$ declare c record; begin
 for c in select conname from pg_constraint
 where conrelid='guidance_requests'::regclass and contype='c'
 and pg_get_constraintdef(oid) like '%reviewed_at%' loop
  execute format('alter table guidance_requests drop constraint %I',c.conname);
 end loop;
end $$;
alter table guidance_requests add constraint guidance_answer_provenance
 check(status<>'answered' or (answer is not null and
 (reviewed_at is not null or (automated_at is not null and reason='grounded_guidance'))));

-- Only the private worker can publish, and only its current, validated stored draft.
-- Citation metadata is constructed from the index, never trusted from generated URLs.
create function enat_guidance_publish(p_id uuid,p_attempt integer,p_epoch bigint)
returns boolean language plpgsql security definer set search_path=pg_catalog,public as $$
declare q public.guidance_requests; d public.guidance_drafts; ctrl public.guidance_control;
 claim jsonb; cid text; ids uuid[]:='{}'; body text:=''; refs jsonb;
begin
 select * into q from public.guidance_requests
 where id=p_id and user_id=public.enat_user_id() for update;
 if q.id is null or q.status<>'processing' or q.attempt<>p_attempt
 or q.review_status in ('in_review','resolved') then return false; end if;
 select * into ctrl from public.guidance_control where id for share;
 if ctrl.mode<>'automatic' or ctrl.epoch<>p_epoch or not ctrl.policy_approved then return false; end if;
 select * into d from public.guidance_drafts where request_id=q.id for share;
 if d.request_id is null or d.attempt<>q.attempt or d.control_epoch<>ctrl.epoch
 or d.release_id is distinct from ctrl.active_release
 or d.draft->'output'->'needs_review' is distinct from 'false'::jsonb
 or d.draft->'output'->>'language' is distinct from q.language then return false; end if;
 if jsonb_typeof(d.draft->'output'->'claims') is distinct from 'array' then return false; end if;
 if jsonb_array_length(d.draft->'output'->'claims') not between 1 and 8 then return false; end if;
 for claim in select value from jsonb_array_elements(d.draft->'output'->'claims') loop
  if jsonb_typeof(claim->'text') is distinct from 'string'
  or length(trim(claim->>'text')) not between 1 and 1000
  or jsonb_typeof(claim->'chunk_ids') is distinct from 'array' then return false; end if;
  if jsonb_array_length(claim->'chunk_ids') not between 1 and 5 then return false; end if;
  body:=body || case when body='' then '' else E'\n\n' end || (claim->>'text');
  for cid in select jsonb_array_elements_text(claim->'chunk_ids') loop
   if not exists(select 1 from jsonb_array_elements(d.draft->'evidence') e where e->>'chunk_id'=cid) then return false; end if;
   if not cid::uuid=any(ids) then ids:=array_append(ids,cid::uuid); end if;
  end loop;
 end loop;
 if length(body)>4000 or cardinality(ids) not between 1 and 5 then return false; end if;
 -- Hold evidence locks until publication commits; revocation cannot race release.
 perform 1 from public.guidance_documents doc join public.guidance_chunks ch on ch.document_id=doc.id
 join public.guidance_releases rel on rel.id=doc.release_id where ch.id=any(ids) for share of doc,rel;
 select jsonb_agg(jsonb_build_object('chunk_id',ch.id,'document_id',doc.id,'title',doc.title,
 'source_url',doc.source_url,'checksum',doc.checksum,'section',ch.section,'pdf_page',ch.pdf_page,'language',doc.language)
 order by ch.id) into refs from public.guidance_chunks ch
 join public.guidance_documents doc on doc.id=ch.document_id
 join public.guidance_releases rel on rel.id=doc.release_id
 where ch.id=any(ids) and doc.release_id=ctrl.active_release and rel.approved and doc.approved
 and not doc.revoked and doc.expires_at>now() and doc.role='clinical';
 if refs is null or jsonb_array_length(refs)<>cardinality(ids) then return false; end if;
 update public.guidance_requests set status='answered',reason='grounded_guidance',answer=body,citations=refs,
 automated_at=now(),completed_at=now(),version=version+1,
 review_status=case when consent_revoked_at is null then 'not_requested' else 'cancelled' end
 where id=q.id;
 insert into public.guidance_events(user_id,request_id,action) values(q.user_id,q.id,'generation_grounded_guidance');
 return true;
end $$;
revoke all on function enat_guidance_publish(uuid,integer,bigint) from public;
grant execute on function enat_guidance_publish(uuid,integer,bigint) to enat_worker;

-- A fallback is always actionable without a connection. Private queue delivery
-- additionally requires the mother's existing explicit consent and active doctor.
create function enat_guidance_escalate(p_id uuid) returns void
language plpgsql security definer set search_path=pg_catalog,public as $$
declare q public.guidance_requests; begin
 select * into q from public.guidance_requests where id=p_id and user_id=public.enat_user_id() for update;
 if q.id is null or q.status<>'fallback' or q.consented_at is null
 or q.consent_revoked_at is not null or q.review_status not in ('not_requested','pending')
 or not public.enat_guidance_connection(q.review_connection_id) then return; end if;
 update public.guidance_requests set review_status='pending' where id=q.id;
end $$;
revoke all on function enat_guidance_escalate(uuid) from public;
grant execute on function enat_guidance_escalate(uuid) to enat_worker;

-- Clinicians can still resolve escalations in automatic mode.
create or replace function enat_guidance_review(p_id uuid,p_action text,p_version integer default null,p_answer text default null,p_citations jsonb default '[]')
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
    if ctrl.mode not in ('human_review','automatic') or not ctrl.policy_approved or p_answer is null or length(trim(p_answer)) not between 1 and 4000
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
