//! ByteTrack, the 3-frame smoother, line crossings and zone membership:
//! a line-for-line port of the vendored roboflow/supervision code under
//! `sv_vendor/` (Kalman filter, Hungarian assignment, track lifecycle), so
//! the same detections give the same tracker ids and the same counts.

use std::collections::{HashMap, HashSet, VecDeque};

pub type Box4 = [f64; 4];

// ----------------------------------------------------------------------------
// IoU + assignment
// ----------------------------------------------------------------------------

pub fn iou(a: &Box4, b: &Box4) -> f64 {
    let iw = (a[2].min(b[2]) - a[0].max(b[0])).max(0.0);
    let ih = (a[3].min(b[3]) - a[1].max(b[1])).max(0.0);
    let inter = iw * ih;
    let union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter;
    if union > 0.0 { inter / union } else { 0.0 }
}

fn iou_cost(a: &[Box4], b: &[Box4]) -> Vec<Vec<f64>> {
    a.iter().map(|x| b.iter().map(|y| 1.0 - iou(x, y)).collect()).collect()
}

/// Minimum-cost assignment (scipy.optimize.linear_sum_assignment) for a
/// rectangular matrix: shortest augmenting paths with potentials.
pub fn hungarian(cost: &[Vec<f64>]) -> Vec<(usize, usize)> {
    let n = cost.len();
    if n == 0 {
        return vec![];
    }
    let m = cost[0].len();
    if m == 0 {
        return vec![];
    }
    if n > m {
        let t: Vec<Vec<f64>> = (0..m).map(|j| (0..n).map(|i| cost[i][j]).collect()).collect();
        let mut r: Vec<(usize, usize)> = hungarian(&t).into_iter().map(|(j, i)| (i, j)).collect();
        r.sort();
        return r;
    }
    // e-maxx formulation, 1-based, rows <= cols.
    let inf = f64::INFINITY;
    let mut u = vec![0.0; n + 1];
    let mut v = vec![0.0; m + 1];
    let mut p = vec![0usize; m + 1];
    let mut way = vec![0usize; m + 1];
    for i in 1..=n {
        p[0] = i;
        let mut j0 = 0;
        let mut minv = vec![inf; m + 1];
        let mut used = vec![false; m + 1];
        loop {
            used[j0] = true;
            let i0 = p[j0];
            let mut delta = inf;
            let mut j1 = 0;
            for j in 1..=m {
                if !used[j] {
                    let cur = cost[i0 - 1][j - 1] - u[i0] - v[j];
                    if cur < minv[j] {
                        minv[j] = cur;
                        way[j] = j0;
                    }
                    if minv[j] < delta {
                        delta = minv[j];
                        j1 = j;
                    }
                }
            }
            for j in 0..=m {
                if used[j] {
                    u[p[j]] += delta;
                    v[j] -= delta;
                } else {
                    minv[j] -= delta;
                }
            }
            j0 = j1;
            if p[j0] == 0 {
                break;
            }
        }
        loop {
            let j1 = way[j0];
            p[j0] = p[j1];
            j0 = j1;
            if j0 == 0 {
                break;
            }
        }
    }
    let mut r: Vec<(usize, usize)> = (1..=m).filter(|&j| p[j] != 0).map(|j| (p[j] - 1, j - 1)).collect();
    r.sort();
    r
}

/// sv_vendor matching.linear_assignment: (matches, unmatched rows, unmatched cols).
pub fn linear_assignment(mut cost: Vec<Vec<f64>>, thresh: f64, n: usize, m: usize) -> (Vec<(usize, usize)>, Vec<usize>, Vec<usize>) {
    if n == 0 || m == 0 {
        return (vec![], (0..n).collect(), (0..m).collect());
    }
    for row in cost.iter_mut() {
        for c in row.iter_mut() {
            if *c > thresh {
                *c = thresh + 1e-4;
            }
        }
    }
    let matches: Vec<(usize, usize)> = hungarian(&cost).into_iter().filter(|&(i, j)| cost[i][j] <= thresh).collect();
    let ra: HashSet<usize> = matches.iter().map(|m| m.0).collect();
    let rb: HashSet<usize> = matches.iter().map(|m| m.1).collect();
    (matches, (0..n).filter(|i| !ra.contains(i)).collect(), (0..m).filter(|j| !rb.contains(j)).collect())
}

// ----------------------------------------------------------------------------
// Kalman filter (x, y, aspect, height + velocities)
// ----------------------------------------------------------------------------

type V8 = [f64; 8];
type M8 = [[f64; 8]; 8];
const W_POS: f64 = 1.0 / 20.0;
const W_VEL: f64 = 1.0 / 160.0;

fn kf_initiate(z: [f64; 4]) -> (V8, M8) {
    let mean = [z[0], z[1], z[2], z[3], 0.0, 0.0, 0.0, 0.0];
    let std = [2.0 * W_POS * z[3], 2.0 * W_POS * z[3], 1e-2, 2.0 * W_POS * z[3], 10.0 * W_VEL * z[3], 10.0 * W_VEL * z[3], 1e-5, 10.0 * W_VEL * z[3]];
    let mut cov = [[0.0; 8]; 8];
    for i in 0..8 {
        cov[i][i] = std[i] * std[i];
    }
    (mean, cov)
}

fn kf_predict(mean: &V8, cov: &M8) -> (V8, M8) {
    let h = mean[3];
    let std = [W_POS * h, W_POS * h, 1e-2, W_POS * h, W_VEL * h, W_VEL * h, 1e-5, W_VEL * h];
    let mut m = *mean;
    for i in 0..4 {
        m[i] += mean[i + 4];
    }
    // F P F^T with F = [[I, I], [0, I]].
    let mut fp = [[0.0; 8]; 8];
    for i in 0..8 {
        for j in 0..8 {
            fp[i][j] = cov[i][j] + if i < 4 { cov[i + 4][j] } else { 0.0 };
        }
    }
    let mut p = [[0.0; 8]; 8];
    for i in 0..8 {
        for j in 0..8 {
            p[i][j] = fp[i][j] + if j < 4 { fp[i][j + 4] } else { 0.0 };
        }
        p[i][i] += std[i] * std[i];
    }
    (m, p)
}

fn kf_update(mean: &V8, cov: &M8, z: [f64; 4]) -> (V8, M8) {
    let h = mean[3];
    let r = [W_POS * h, W_POS * h, 1e-1, W_POS * h];
    let mut s = [[0.0; 4]; 4];
    for i in 0..4 {
        for j in 0..4 {
            s[i][j] = cov[i][j];
        }
        s[i][i] += r[i] * r[i];
    }
    // Cholesky S = L L^T.
    let mut l = [[0.0; 4]; 4];
    for i in 0..4 {
        for j in 0..=i {
            let mut sum = s[i][j];
            for k in 0..j {
                sum -= l[i][k] * l[j][k];
            }
            if i == j {
                l[i][j] = sum.max(1e-300).sqrt();
            } else {
                l[i][j] = sum / l[j][j];
            }
        }
    }
    let solve = |b: [f64; 4]| -> [f64; 4] {
        let mut y = [0.0; 4];
        for i in 0..4 {
            let mut sum = b[i];
            for k in 0..i {
                sum -= l[i][k] * y[k];
            }
            y[i] = sum / l[i][i];
        }
        let mut x = [0.0; 4];
        for i in (0..4).rev() {
            let mut sum = y[i];
            for k in i + 1..4 {
                sum -= l[k][i] * x[k];
            }
            x[i] = sum / l[i][i];
        }
        x
    };
    // K (8x4) = P H^T S^-1; row r of K solves S k = (P H^T)[r]^T (S symmetric).
    let mut k = [[0.0; 4]; 8];
    for row in 0..8 {
        k[row] = solve([cov[row][0], cov[row][1], cov[row][2], cov[row][3]]);
    }
    let innov = [z[0] - mean[0], z[1] - mean[1], z[2] - mean[2], z[3] - mean[3]];
    let mut nm = *mean;
    for i in 0..8 {
        for j in 0..4 {
            nm[i] += k[i][j] * innov[j];
        }
    }
    // P - K S K^T
    let mut ks = [[0.0; 4]; 8];
    for i in 0..8 {
        for j in 0..4 {
            for t in 0..4 {
                ks[i][j] += k[i][t] * s[t][j];
            }
        }
    }
    let mut np = *cov;
    for i in 0..8 {
        for j in 0..8 {
            let mut v = 0.0;
            for t in 0..4 {
                v += ks[i][t] * k[j][t];
            }
            np[i][j] -= v;
        }
    }
    (nm, np)
}

// ----------------------------------------------------------------------------
// ByteTrack
// ----------------------------------------------------------------------------

#[derive(Clone, Copy, PartialEq, Debug)]
enum State {
    New,
    Tracked,
    Lost,
    Removed,
}

#[derive(Clone, Debug)]
struct STrack {
    tlwh0: [f64; 4],
    mean: Option<V8>,
    cov: M8,
    state: State,
    is_activated: bool,
    start_frame: u64,
    frame_id: u64,
    score: f64,
    tracklet_len: u32,
    internal_id: i64,
    external_id: i64,
}

fn tlbr_to_tlwh(b: &Box4) -> [f64; 4] {
    [b[0], b[1], b[2] - b[0], b[3] - b[1]]
}

fn tlwh_to_xyah(t: [f64; 4]) -> [f64; 4] {
    [t[0] + t[2] / 2.0, t[1] + t[3] / 2.0, t[2] / t[3], t[3]]
}

impl STrack {
    fn new(tlbr: &Box4, score: f64) -> STrack {
        STrack {
            tlwh0: tlbr_to_tlwh(tlbr),
            mean: None,
            cov: [[0.0; 8]; 8],
            state: State::New,
            is_activated: false,
            start_frame: 0,
            frame_id: 0,
            score,
            tracklet_len: 0,
            internal_id: -1,
            external_id: -1,
        }
    }

    fn tlwh(&self) -> [f64; 4] {
        match &self.mean {
            None => self.tlwh0,
            Some(m) => {
                let w = m[2] * m[3];
                [m[0] - w / 2.0, m[1] - m[3] / 2.0, w, m[3]]
            }
        }
    }

    fn tlbr(&self) -> Box4 {
        let t = self.tlwh();
        [t[0], t[1], t[0] + t[2], t[1] + t[3]]
    }
}

pub struct ByteTrack {
    track_activation_threshold: f64,
    minimum_matching_threshold: f64,
    det_thresh: f64,
    max_time_lost: u64,
    minimum_consecutive_frames: u32,
    frame_id: u64,
    tracks: Vec<STrack>, // arena, indexed by the lists below
    tracked: Vec<usize>,
    lost: Vec<usize>,
    removed: Vec<usize>,
    next_internal: i64,
    next_external: i64,
}

impl ByteTrack {
    pub fn new(track_activation_threshold: f64, lost_track_buffer: u32, minimum_matching_threshold: f64, frame_rate: u32, minimum_consecutive_frames: u32) -> ByteTrack {
        ByteTrack {
            track_activation_threshold,
            minimum_matching_threshold,
            det_thresh: track_activation_threshold + 0.1,
            max_time_lost: (frame_rate as f64 / 30.0 * lost_track_buffer as f64) as u64,
            minimum_consecutive_frames,
            frame_id: 0,
            tracks: Vec::new(),
            tracked: Vec::new(),
            lost: Vec::new(),
            removed: Vec::new(),
            next_internal: 0,
            next_external: 1,
        }
    }

    fn activate(&mut self, t: usize) {
        let frame_id = self.frame_id;
        let id = self.next_internal;
        self.next_internal += 1;
        let mcf = self.minimum_consecutive_frames;
        let ext = if mcf == 1 {
            let e = self.next_external;
            self.next_external += 1;
            Some(e)
        } else {
            None
        };
        let tr = &mut self.tracks[t];
        tr.internal_id = id;
        let (m, c) = kf_initiate(tlwh_to_xyah(tr.tlwh0));
        tr.mean = Some(m);
        tr.cov = c;
        tr.tracklet_len = 0;
        tr.state = State::Tracked;
        if frame_id == 1 {
            tr.is_activated = true;
        }
        if let Some(e) = ext {
            tr.external_id = e;
        }
        tr.frame_id = frame_id;
        tr.start_frame = frame_id;
    }

    fn update_track(&mut self, t: usize, det: usize) {
        let new_tlwh = self.tracks[det].tlwh();
        let score = self.tracks[det].score;
        let frame_id = self.frame_id;
        let mcf = self.minimum_consecutive_frames;
        let tr = &mut self.tracks[t];
        tr.frame_id = frame_id;
        tr.tracklet_len += 1;
        let (m, c) = kf_update(tr.mean.as_ref().unwrap(), &tr.cov, tlwh_to_xyah(new_tlwh));
        tr.mean = Some(m);
        tr.cov = c;
        tr.state = State::Tracked;
        let mut need_ext = false;
        if tr.tracklet_len == mcf {
            tr.is_activated = true;
            need_ext = tr.external_id == -1;
        }
        tr.score = score;
        if need_ext {
            let e = self.next_external;
            self.next_external += 1;
            self.tracks[t].external_id = e;
        }
    }

    fn re_activate(&mut self, t: usize, det: usize) {
        let new_tlwh = self.tracks[det].tlwh();
        let score = self.tracks[det].score;
        let frame_id = self.frame_id;
        let tr = &mut self.tracks[t];
        let (m, c) = kf_update(tr.mean.as_ref().unwrap(), &tr.cov, tlwh_to_xyah(new_tlwh));
        tr.mean = Some(m);
        tr.cov = c;
        tr.tracklet_len = 0;
        tr.state = State::Tracked;
        tr.frame_id = frame_id;
        tr.score = score;
    }

    fn joint(&self, a: &[usize], b: &[usize]) -> Vec<usize> {
        let mut seen = HashSet::new();
        let mut out = Vec::new();
        for &t in a.iter().chain(b.iter()) {
            if seen.insert(self.tracks[t].internal_id) {
                out.push(t);
            }
        }
        out
    }

    fn sub(&self, a: &[usize], b: &[usize]) -> Vec<usize> {
        // dict keyed by internal id: a later duplicate replaces the value
        // but keeps the first one's position.
        let mut order: Vec<i64> = Vec::new();
        let mut by_id: HashMap<i64, usize> = HashMap::new();
        for &t in a {
            let id = self.tracks[t].internal_id;
            if by_id.insert(id, t).is_none() {
                order.push(id);
            }
        }
        let drop: HashSet<i64> = b.iter().map(|&t| self.tracks[t].internal_id).collect();
        order.into_iter().filter(|id| !drop.contains(id)).map(|id| by_id[&id]).collect()
    }

    fn tlbrs(&self, ix: &[usize]) -> Vec<Box4> {
        ix.iter().map(|&t| self.tracks[t].tlbr()).collect()
    }

    fn fuse_score(&self, mut cost: Vec<Vec<f64>>, dets: &[usize]) -> Vec<Vec<f64>> {
        for row in cost.iter_mut() {
            for (j, c) in row.iter_mut().enumerate() {
                *c = 1.0 - (1.0 - *c) * self.tracks[dets[j]].score;
            }
        }
        cost
    }

    /// One frame of `update_with_tensors`; returns the output tracks
    /// (activated, tracked) as arena indices.
    fn step(&mut self, boxes: &[Box4], scores: &[f64]) -> Vec<usize> {
        self.frame_id += 1;
        let mut activated = Vec::new();
        let mut refind = Vec::new();
        let mut lost_new = Vec::new();
        let mut removed_new = Vec::new();

        let mut dets = Vec::new();
        let mut dets_second = Vec::new();
        for (b, &s) in boxes.iter().zip(scores) {
            if s > self.track_activation_threshold {
                self.tracks.push(STrack::new(b, s));
                dets.push(self.tracks.len() - 1);
            } else if s > 0.1 {
                self.tracks.push(STrack::new(b, s));
                dets_second.push(self.tracks.len() - 1);
            }
        }

        let (mut unconfirmed, mut tracked_pool) = (Vec::new(), Vec::new());
        for &t in &self.tracked {
            if !self.tracks[t].is_activated { unconfirmed.push(t) } else { tracked_pool.push(t) }
        }
        let pool = self.joint(&tracked_pool, &self.lost.clone());
        for &t in &pool {
            let tr = &mut self.tracks[t];
            let mut m = tr.mean.unwrap();
            if tr.state != State::Tracked {
                m[7] = 0.0;
            }
            let (nm, nc) = kf_predict(&m, &tr.cov);
            tr.mean = Some(nm);
            tr.cov = nc;
        }
        let cost = self.fuse_score(iou_cost(&self.tlbrs(&pool), &self.tlbrs(&dets)), &dets);
        let (matches, u_track, u_det) = linear_assignment(cost, self.minimum_matching_threshold, pool.len(), dets.len());
        for (it, id) in matches {
            let (t, d) = (pool[it], dets[id]);
            if self.tracks[t].state == State::Tracked {
                self.update_track(t, d);
                activated.push(t);
            } else {
                self.re_activate(t, d);
                refind.push(t);
            }
        }

        let r_tracked: Vec<usize> = u_track.iter().map(|&i| pool[i]).filter(|&t| self.tracks[t].state == State::Tracked).collect();
        let cost = iou_cost(&self.tlbrs(&r_tracked), &self.tlbrs(&dets_second));
        let (matches, u_track2, _) = linear_assignment(cost, 0.5, r_tracked.len(), dets_second.len());
        for (it, id) in matches {
            let (t, d) = (r_tracked[it], dets_second[id]);
            if self.tracks[t].state == State::Tracked {
                self.update_track(t, d);
                activated.push(t);
            } else {
                self.re_activate(t, d);
                refind.push(t);
            }
        }
        for it in u_track2 {
            let t = r_tracked[it];
            if self.tracks[t].state != State::Lost {
                self.tracks[t].state = State::Lost;
                lost_new.push(t);
            }
        }

        let rest: Vec<usize> = u_det.iter().map(|&i| dets[i]).collect();
        let cost = self.fuse_score(iou_cost(&self.tlbrs(&unconfirmed), &self.tlbrs(&rest)), &rest);
        let (matches, u_unconf, u_rest) = linear_assignment(cost, 0.7, unconfirmed.len(), rest.len());
        for (it, id) in matches {
            self.update_track(unconfirmed[it], rest[id]);
            activated.push(unconfirmed[it]);
        }
        for it in u_unconf {
            let t = unconfirmed[it];
            self.tracks[t].state = State::Removed;
            removed_new.push(t);
        }
        for id in u_rest {
            let t = rest[id];
            if self.tracks[t].score < self.det_thresh {
                continue;
            }
            self.activate(t);
            activated.push(t);
        }
        for &t in &self.lost.clone() {
            if self.frame_id - self.tracks[t].frame_id > self.max_time_lost {
                self.tracks[t].state = State::Removed;
                removed_new.push(t);
            }
        }

        let still: Vec<usize> = self.tracked.iter().copied().filter(|&t| self.tracks[t].state == State::Tracked).collect();
        let mut tracked = self.joint(&still, &activated);
        tracked = self.joint(&tracked, &refind);
        let mut lost = self.sub(&self.lost.clone(), &tracked);
        lost.extend(lost_new);
        lost = self.sub(&lost, &self.removed.clone());
        self.removed = removed_new;
        let (tracked, lost) = self.remove_duplicates(tracked, lost);
        self.tracked = tracked;
        self.lost = lost;
        self.compact();
        self.tracked.iter().copied().filter(|&t| self.tracks[t].is_activated).collect()
    }

    fn remove_duplicates(&self, a: Vec<usize>, b: Vec<usize>) -> (Vec<usize>, Vec<usize>) {
        let (ta, tb) = (self.tlbrs(&a), self.tlbrs(&b));
        let mut da = HashSet::new();
        let mut db = HashSet::new();
        for (i, x) in ta.iter().enumerate() {
            for (j, y) in tb.iter().enumerate() {
                if 1.0 - iou(x, y) < 0.15 {
                    let time_a = self.tracks[a[i]].frame_id - self.tracks[a[i]].start_frame;
                    let time_b = self.tracks[b[j]].frame_id - self.tracks[b[j]].start_frame;
                    if time_a > time_b { db.insert(j); } else { da.insert(i); }
                }
            }
        }
        (
            a.into_iter().enumerate().filter(|(i, _)| !da.contains(i)).map(|(_, t)| t).collect(),
            b.into_iter().enumerate().filter(|(j, _)| !db.contains(j)).map(|(_, t)| t).collect(),
        )
    }

    /// Drop arena entries no list refers to any more.
    fn compact(&mut self) {
        let live: Vec<usize> = self.tracked.iter().chain(self.lost.iter()).chain(self.removed.iter()).copied().collect();
        let mut remap = HashMap::new();
        let mut arena = Vec::with_capacity(live.len());
        for t in live {
            remap.entry(t).or_insert_with(|| {
                arena.push(self.tracks[t].clone());
                arena.len() - 1
            });
        }
        self.tracks = arena;
        for list in [&mut self.tracked, &mut self.lost, &mut self.removed] {
            for t in list.iter_mut() {
                *t = remap[t];
            }
        }
    }

    /// `update_with_detections`: tracker id per input detection (-1 = not tracked).
    pub fn update(&mut self, boxes: &[Box4], scores: &[f64]) -> Vec<i64> {
        let out = self.step(boxes, scores);
        let mut ids = vec![-1i64; boxes.len()];
        if out.is_empty() {
            return ids;
        }
        let tb = self.tlbrs(&out);
        let cost = iou_cost(boxes, &tb);
        let (matches, _, _) = linear_assignment(cost, 0.5, boxes.len(), tb.len());
        for (d, t) in matches {
            ids[d] = self.tracks[out[t]].external_id;
        }
        ids
    }
}

// ----------------------------------------------------------------------------
// DetectionsSmoother
// ----------------------------------------------------------------------------

pub struct Smoother {
    length: usize,
    tracks: Vec<(i64, VecDeque<Option<(Box4, f64)>>)>,
}

impl Smoother {
    pub fn new(length: usize) -> Smoother {
        Smoother { length: length.max(1), tracks: Vec::new() }
    }

    /// Input: tracked detections (box, confidence, id). Output in track order.
    pub fn update(&mut self, dets: &[(Box4, f64, i64)]) -> Vec<(Box4, f64, i64)> {
        let len = self.length;
        let push = |q: &mut VecDeque<Option<(Box4, f64)>>, v| {
            q.push_back(v);
            while q.len() > len {
                q.pop_front();
            }
        };
        for &(b, c, id) in dets {
            match self.tracks.iter_mut().find(|t| t.0 == id) {
                Some(t) => push(&mut t.1, Some((b, c))),
                None => {
                    let mut q = VecDeque::new();
                    q.push_back(Some((b, c)));
                    self.tracks.push((id, q));
                }
            }
        }
        let present: HashSet<i64> = dets.iter().map(|d| d.2).collect();
        for t in self.tracks.iter_mut() {
            if !present.contains(&t.0) {
                push(&mut t.1, None);
            }
        }
        self.tracks.retain(|t| t.1.iter().any(|d| d.is_some()));
        self.tracks
            .iter()
            .map(|(id, q)| {
                let got: Vec<&(Box4, f64)> = q.iter().flatten().collect();
                let n = got.len() as f64;
                let mut b = [0.0; 4];
                for g in &got {
                    for k in 0..4 {
                        b[k] += g.0[k];
                    }
                }
                for v in b.iter_mut() {
                    *v /= n;
                }
                (b, got.iter().map(|g| g.1).sum::<f64>() / n, *id)
            })
            .collect()
    }
}

// ----------------------------------------------------------------------------
// Anchors, LineZone, PolygonZone
// ----------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Anchor {
    Center,
    CenterLeft,
    CenterRight,
    TopCenter,
    TopLeft,
    TopRight,
    BottomLeft,
    BottomCenter,
    BottomRight,
}

impl Anchor {
    pub fn parse(s: &str) -> Option<Anchor> {
        Some(match s.to_ascii_uppercase().as_str() {
            "CENTER" => Anchor::Center,
            "CENTER_LEFT" => Anchor::CenterLeft,
            "CENTER_RIGHT" => Anchor::CenterRight,
            "TOP_CENTER" => Anchor::TopCenter,
            "TOP_LEFT" => Anchor::TopLeft,
            "TOP_RIGHT" => Anchor::TopRight,
            "BOTTOM_LEFT" => Anchor::BottomLeft,
            "BOTTOM_CENTER" => Anchor::BottomCenter,
            "BOTTOM_RIGHT" => Anchor::BottomRight,
            _ => return None,
        })
    }

    pub fn point(&self, b: &Box4) -> (f64, f64) {
        let (cx, cy) = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0);
        match self {
            Anchor::Center => (cx, cy),
            Anchor::CenterLeft => (b[0], cy),
            Anchor::CenterRight => (b[2], cy),
            Anchor::TopCenter => (cx, b[1]),
            Anchor::TopLeft => (b[0], b[1]),
            Anchor::TopRight => (b[2], b[1]),
            Anchor::BottomLeft => (b[0], b[3]),
            Anchor::BottomCenter => (cx, b[3]),
            Anchor::BottomRight => (b[2], b[3]),
        }
    }
}

#[derive(Clone, Copy)]
struct Seg {
    sx: f64,
    sy: f64,
    ex: f64,
    ey: f64,
}

impl Seg {
    fn cross(&self, p: (f64, f64)) -> f64 {
        (self.ex - self.sx) * (p.1 - self.sy) - (self.ey - self.sy) * (p.0 - self.sx)
    }
}

pub struct LineZone {
    vector: Seg,
    limits: (Seg, Seg),
    anchors: Vec<Anchor>,
    history_len: usize,
    history: HashMap<i64, VecDeque<bool>>,
    pub in_count: u64,
    pub out_count: u64,
}

impl LineZone {
    pub fn new(x1: f64, y1: f64, x2: f64, y2: f64, anchors: Vec<Anchor>, minimum_crossing_threshold: usize) -> Result<LineZone, String> {
        let mag = ((x2 - x1).powi(2) + (y2 - y1).powi(2)).sqrt();
        if mag == 0.0 {
            return Err("The magnitude of the vector cannot be zero.".into());
        }
        if anchors.is_empty() {
            return Err("Triggering anchors cannot be empty.".into());
        }
        let (ux, uy) = ((x2 - x1) / mag, (y2 - y1) / mag);
        let (px, py) = (-uy, ux);
        Ok(LineZone {
            vector: Seg { sx: x1, sy: y1, ex: x2, ey: y2 },
            limits: (Seg { sx: x1, sy: y1, ex: x1 + px, ey: y1 + py }, Seg { sx: x2, sy: y2, ex: x2 - px, ey: y2 - py }),
            anchors,
            history_len: (minimum_crossing_threshold + 1).max(2),
            history: HashMap::new(),
            in_count: 0,
            out_count: 0,
        })
    }

    /// Returns (crossed_in, crossed_out) per detection.
    pub fn trigger(&mut self, boxes: &[Box4], ids: &[i64]) -> (Vec<bool>, Vec<bool>) {
        let mut cin = vec![false; boxes.len()];
        let mut cout = vec![false; boxes.len()];
        for (i, (b, &id)) in boxes.iter().zip(ids).enumerate() {
            let pts: Vec<(f64, f64)> = self.anchors.iter().map(|a| a.point(b)).collect();
            let in_limits = pts.iter().all(|&p| (self.limits.0.cross(p) > 0.0) == (self.limits.1.cross(p) > 0.0));
            if !in_limits {
                continue;
            }
            let trig: Vec<bool> = pts.iter().map(|&p| self.vector.cross(p) < 0.0).collect();
            let left = trig.iter().any(|&t| t);
            let right = trig.iter().any(|&t| !t);
            if left && right {
                continue;
            }
            let h = self.history.entry(id).or_default();
            h.push_back(left);
            while h.len() > self.history_len {
                h.pop_front();
            }
            if h.len() < self.history_len {
                continue;
            }
            let oldest = h[0];
            if h.iter().filter(|&&x| x == oldest).count() > 1 {
                continue;
            }
            if left {
                self.in_count += 1;
                cin[i] = true;
            } else {
                self.out_count += 1;
                cout[i] = true;
            }
        }
        (cin, cout)
    }
}

/// Ray casting (yolo_detector.point_in_polygon).
pub fn point_in_polygon(x: f64, y: f64, pts: &[(f64, f64)]) -> bool {
    if pts.len() < 3 {
        return false;
    }
    let mut inside = false;
    let mut j = pts.len() - 1;
    for i in 0..pts.len() {
        let (xi, yi) = pts[i];
        let (xj, yj) = pts[j];
        if (yi > y) != (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi {
            inside = !inside;
        }
        j = i;
    }
    inside
}

fn seg_dist(px: f64, py: f64, a: (f64, f64), b: (f64, f64)) -> f64 {
    let (dx, dy) = (b.0 - a.0, b.1 - a.1);
    let l2 = dx * dx + dy * dy;
    let t = if l2 == 0.0 { 0.0 } else { (((px - a.0) * dx + (py - a.1) * dy) / l2).clamp(0.0, 1.0) };
    ((px - a.0 - t * dx).powi(2) + (py - a.1 - t * dy).powi(2)).sqrt()
}

/// sv_vendor PolygonZone: integer polygon, boxes clipped to the polygon's
/// extent, anchors rounded up to a pixel, pixel inside the filled polygon
/// (interior or on its outline, as cv2.fillPoly draws it).
pub struct PolygonZone {
    pts: Vec<(f64, f64)>,
    anchors: Vec<Anchor>,
    res_w: f64,
    res_h: f64,
}

impl PolygonZone {
    pub fn new(points: &[(f64, f64)], anchors: Vec<Anchor>) -> Result<PolygonZone, String> {
        if points.len() < 3 {
            return Err("a polygon needs 3 points".into());
        }
        if anchors.is_empty() {
            return Err("Triggering anchors cannot be empty.".into());
        }
        let pts: Vec<(f64, f64)> = points.iter().map(|p| (p.0.trunc(), p.1.trunc())).collect();
        let xmax = points.iter().map(|p| p.0).fold(f64::MIN, f64::max);
        let ymax = points.iter().map(|p| p.1).fold(f64::MIN, f64::max);
        Ok(PolygonZone { pts, anchors, res_w: xmax + 1.0, res_h: ymax + 1.0 })
    }

    fn pixel_in(&self, x: i64, y: i64) -> bool {
        let (px, py) = (x as f64, y as f64);
        if point_in_polygon(px, py, &self.pts) {
            return true;
        }
        let n = self.pts.len();
        (0..n).any(|i| seg_dist(px, py, self.pts[i], self.pts[(i + 1) % n]) <= 0.5)
    }

    pub fn trigger(&self, boxes: &[Box4]) -> Vec<bool> {
        boxes
            .iter()
            .map(|b| {
                let c = [b[0].clamp(0.0, self.res_w), b[1].clamp(0.0, self.res_h), b[2].clamp(0.0, self.res_w), b[3].clamp(0.0, self.res_h)];
                self.anchors.iter().all(|a| {
                    let (x, y) = a.point(&c);
                    self.pixel_in(x.ceil() as i64, y.ceil() as i64)
                })
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hungarian_small() {
        let c = vec![vec![4.0, 1.0, 3.0], vec![2.0, 0.0, 5.0], vec![3.0, 2.0, 2.0]];
        let r = hungarian(&c);
        let total: f64 = r.iter().map(|&(i, j)| c[i][j]).sum();
        assert_eq!(total, 5.0);
        let rect = vec![vec![1.0, 2.0], vec![0.5, 9.0], vec![3.0, 0.1]];
        let r = hungarian(&rect);
        assert_eq!(r, vec![(1, 0), (2, 1)]);
    }

    #[test]
    fn tracks_a_walking_box() {
        let mut bt = ByteTrack::new(0.25, 30, 0.8, 30, 1);
        let mut ids = Vec::new();
        for f in 0..20 {
            let x = 100.0 + f as f64 * 5.0;
            let got = bt.update(&[[x, 100.0, x + 50.0, 200.0], [600.0, 100.0, 650.0, 200.0]], &[1.0, 1.0]);
            ids.push(got);
        }
        assert_eq!(ids[0], vec![1, 2]);
        assert!(ids.iter().all(|v| v == &vec![1, 2]));
        // Gone for a few frames then back: same id from the lost pool.
        for _ in 0..3 {
            bt.update(&[[600.0, 100.0, 650.0, 200.0]], &[1.0]);
        }
        let back = bt.update(&[[200.0, 100.0, 250.0, 200.0], [600.0, 100.0, 650.0, 200.0]], &[1.0, 1.0]);
        assert_eq!(back, vec![1, 2]);
    }

    #[test]
    fn line_counts_both_ways() {
        let mut lz = LineZone::new(0.0, 300.0, 1000.0, 300.0, vec![Anchor::BottomCenter], 1).unwrap();
        lz.trigger(&[[100.0, 100.0, 150.0, 250.0]], &[1]);
        lz.trigger(&[[100.0, 200.0, 150.0, 350.0]], &[1]);
        assert_eq!((lz.in_count, lz.out_count), (0, 1));
        lz.trigger(&[[100.0, 100.0, 150.0, 250.0]], &[1]);
        assert_eq!((lz.in_count, lz.out_count), (1, 1));
    }

    #[test]
    fn polygon_membership() {
        let z = PolygonZone::new(&[(100.0, 100.0), (300.0, 100.0), (300.0, 300.0), (100.0, 300.0)], vec![Anchor::Center]).unwrap();
        assert_eq!(z.trigger(&[[150.0, 150.0, 250.0, 250.0], [400.0, 400.0, 500.0, 500.0], [280.0, 280.0, 320.0, 320.0]]), vec![true, false, true]);
    }

    #[test]
    fn smoother_averages() {
        let mut s = Smoother::new(3);
        s.update(&[([0.0, 0.0, 10.0, 10.0], 1.0, 7)]);
        let out = s.update(&[([2.0, 0.0, 12.0, 10.0], 0.5, 7)]);
        assert_eq!(out.len(), 1);
        assert!((out[0].0[0] - 1.0).abs() < 1e-9 && (out[0].1 - 0.75).abs() < 1e-9);
        s.update(&[]);
        s.update(&[]);
        assert_eq!(s.update(&[]).len(), 0);
    }
}
