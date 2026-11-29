use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::mpsc::sync_channel;
use std::sync::Mutex;
use std::time::{Duration, Instant};

use rayon::prelude::*;
use serde_json::json;
use windows_sys::Win32::Foundation::{CloseHandle, GetLastError, GENERIC_READ, HANDLE, INVALID_HANDLE_VALUE};
use windows_sys::Win32::Storage::FileSystem::{
    CreateFileW, GetDriveTypeW, GetVolumeInformationW, ReadFile, SetFilePointerEx, FILE_BEGIN,
    FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
};
use windows_sys::Win32::System::Ioctl::FSCTL_GET_NTFS_VOLUME_DATA;
use windows_sys::Win32::System::IO::DeviceIoControl;

use crate::classifier::{
    fast_to_lowercase, is_downloads_folder, normal_win_path, split_ext, split_win_parts,
    Classifier, FolderInfo, InheritedRoots,
};
use crate::config::{EngineStrings, ScanConfig};
use crate::events::Emitter;
use crate::model::{
    age_sensitive_flag, filetime_to_ns, is_unsafe_attrs, join_win, to_wide_null, wide_to_string,
    AgeSensitiveEntry, CachedDirEntry, FileRow, FolderNode, IssueRow, MftCacheData, StringPool,
    MAX_ISSUES,
};
use crate::win_walk::{format_link_reason, live_check_reparse_or_recall};

pub const ROOT_RECORD: u64 = 5;
pub const REF_MASK: u64 = (1u64 << 48) - 1;
pub const BLOCK_CHUNK: usize = 4 * 1024 * 1024;
pub const RECORDS_PER_BLOCK: usize = 32;
pub const MAX_RECORDS: u64 = 20_000_000;
const REPARSE: u32 = 0x400;

pub fn unix_now_ns() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos().min(i64::MAX as u128) as i64)
        .unwrap_or(0)
}

#[inline]
pub fn block_of_ref(reference: u64) -> u32 {
    ((reference & REF_MASK) / (RECORDS_PER_BLOCK as u64)) as u32
}

#[derive(Debug)]
pub enum MftError {
    Unsupported(String),
    Os(i32, String),
    Cancelled,
}

pub struct VolumeMftHandle {
    handle: HANDLE,
    pub sector: u32,
    pub cluster: u32,
    pub record_size: u32,
    pub length: u64,
    pub start_lcn: i64,
    pub clusters: i64,
    pub serial: u64,
    pub runs: Vec<(u64, u64)>,
}

impl Drop for VolumeMftHandle {
    fn drop(&mut self) {
        if self.handle != INVALID_HANDLE_VALUE && !self.handle.is_null() {
            unsafe { CloseHandle(self.handle) };
        }
    }
}

struct AlignedBuf {
    raw: Vec<u8>,
    offset: usize,
    cap: usize,
}

impl AlignedBuf {
    fn new(cap: usize, alignment: usize) -> Self {
        let raw = vec![0u8; cap + alignment];
        let ptr = raw.as_ptr() as usize;
        let rem = ptr % alignment;
        let offset = if rem == 0 { 0 } else { alignment - rem };
        Self { raw, offset, cap }
    }

    fn as_mut_slice(&mut self, len: usize) -> &mut [u8] {
        &mut self.raw[self.offset..self.offset + len.min(self.cap)]
    }

    fn as_slice(&self, len: usize) -> &[u8] {
        &self.raw[self.offset..self.offset + len.min(self.cap)]
    }
}

fn read_volume_at<'a>(
    handle: HANDLE,
    sector: u32,
    volume_bytes: u64,
    buf: &'a mut AlignedBuf,
    offset: u64,
    size: usize,
    strings: &EngineStrings,
) -> Result<&'a [u8], MftError> {
    let sec = sector as usize;
    let padded = (size + sec - 1) / sec * sec;
    if offset % (sector as u64) != 0
        || padded == 0
        || padded > BLOCK_CHUNK
        || offset + (padded as u64) > volume_bytes
    {
        return Err(MftError::Unsupported(strings.ntfs_bad_range.clone()));
    }
    let mut new_pos: i64 = 0;
    let ok_seek = unsafe { SetFilePointerEx(handle, offset as i64, &mut new_pos, FILE_BEGIN) };
    if ok_seek == 0 {
        let code = unsafe { GetLastError() } as i32;
        return Err(MftError::Os(
            code,
            std::io::Error::from_raw_os_error(code).to_string(),
        ));
    }
    let mut read_bytes: u32 = 0;
    let ok_read = unsafe {
        ReadFile(
            handle,
            buf.as_mut_slice(padded).as_mut_ptr() as *mut _,
            padded as u32,
            &mut read_bytes,
            std::ptr::null_mut(),
        )
    };
    if ok_read == 0 {
        let code = unsafe { GetLastError() } as i32;
        return Err(MftError::Os(
            code,
            std::io::Error::from_raw_os_error(code).to_string(),
        ));
    }
    if read_bytes as usize != padded {
        return Err(MftError::Unsupported(strings.ntfs_short_read.clone()));
    }
    Ok(&buf.as_slice(padded)[..size])
}

pub fn open_volume_mft(root: &str, strings: &EngineStrings) -> Result<VolumeMftHandle, MftError> {
    let wide_root = to_wide_null(root);
    let drive_type = unsafe { GetDriveTypeW(wide_root.as_ptr()) };
    if drive_type != 2 && drive_type != 3 {
        return Err(MftError::Unsupported(strings.ntfs_local_only.clone()));
    }
    let mut fs_buf = [0u16; 32];
    let ok_fs = unsafe {
        GetVolumeInformationW(
            wide_root.as_ptr(),
            std::ptr::null_mut(),
            0,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            fs_buf.as_mut_ptr(),
            fs_buf.len() as u32,
        )
    };
    if ok_fs == 0 {
        let code = unsafe { GetLastError() } as i32;
        return Err(MftError::Os(
            code,
            std::io::Error::from_raw_os_error(code).to_string(),
        ));
    }
    let fs_name = wide_to_string(&fs_buf);
    if fs_name != "NTFS" {
        return Err(MftError::Unsupported(
            strings.ntfs_non_ntfs_tpl.replace("{fs}", &fs_name),
        ));
    }

    let device = format!("\\\\.\\{}", &root[..2]);
    let wide_dev = to_wide_null(&device);
    let handle = unsafe {
        CreateFileW(
            wide_dev.as_ptr(),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            std::ptr::null(),
            OPEN_EXISTING,
            0,
            std::ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE || handle.is_null() {
        let code = unsafe { GetLastError() } as i32;
        return Err(MftError::Os(
            code,
            std::io::Error::from_raw_os_error(code).to_string(),
        ));
    }

    let mut ioctl_buf = [0u8; 256];
    let mut returned: u32 = 0;
    let ok_ioctl = unsafe {
        DeviceIoControl(
            handle,
            FSCTL_GET_NTFS_VOLUME_DATA,
            std::ptr::null(),
            0,
            ioctl_buf.as_mut_ptr() as *mut _,
            ioctl_buf.len() as u32,
            &mut returned,
            std::ptr::null_mut(),
        )
    };
    if ok_ioctl == 0 {
        let code = unsafe { GetLastError() } as i32;
        unsafe { CloseHandle(handle) };
        return Err(MftError::Os(
            code,
            std::io::Error::from_raw_os_error(code).to_string(),
        ));
    }

    let wrap_err = |err: MftError| -> MftError {
        unsafe { CloseHandle(handle) };
        err
    };

    if returned < 104 {
        return Err(wrap_err(MftError::Unsupported(strings.ntfs_need_31.clone())));
    }
    let major = u16::from_le_bytes([ioctl_buf[100], ioctl_buf[101]]);
    let minor = u16::from_le_bytes([ioctl_buf[102], ioctl_buf[103]]);
    if (major, minor) != (3, 1) {
        return Err(wrap_err(MftError::Unsupported(strings.ntfs_need_31.clone())));
    }
    let serial = u64::from_le_bytes(ioctl_buf[0..8].try_into().unwrap());
    let clusters = i64::from_le_bytes(ioctl_buf[16..24].try_into().unwrap());
    let sector = u32::from_le_bytes(ioctl_buf[40..44].try_into().unwrap());
    let cluster = u32::from_le_bytes(ioctl_buf[44..48].try_into().unwrap());
    let record_size = u32::from_le_bytes(ioctl_buf[48..52].try_into().unwrap());
    let length_signed = i64::from_le_bytes(ioctl_buf[56..64].try_into().unwrap());
    let location = i64::from_le_bytes(ioctl_buf[64..72].try_into().unwrap());

    if !matches!(sector, 512 | 1024 | 2048 | 4096)
        || cluster < sector
        || cluster % sector != 0
        || !(512..=65536).contains(&record_size)
        || (record_size & (record_size - 1)) != 0
        || location <= 0
        || clusters <= location
        || length_signed <= 0
        || (length_signed as u64) % (record_size as u64) != 0
        || !((16..=MAX_RECORDS).contains(&((length_signed as u64) / (record_size as u64))))
    {
        return Err(wrap_err(MftError::Unsupported(
            strings.ntfs_out_of_range.clone(),
        )));
    }

    let length = length_signed as u64;
    let volume_bytes = (clusters as u64) * (cluster as u64);
    let mut aligned = AlignedBuf::new(BLOCK_CHUNK, sector.max(4096) as usize);
    let first_raw = match read_volume_at(
        handle,
        sector,
        volume_bytes,
        &mut aligned,
        (location as u64) * (cluster as u64),
        record_size as usize,
        strings,
    ) {
        Ok(b) => b.to_vec(),
        Err(e) => return Err(wrap_err(e)),
    };

    let fixed = match fix_record(&first_raw, sector, strings) {
        Ok(f) => f,
        Err(e) => return Err(wrap_err(e)),
    };
    let runs = match resolve_mft_runs(
        handle,
        sector,
        clusters,
        cluster as u64,
        record_size as usize,
        length,
        &fixed,
        &mut aligned,
        strings,
    ) {
        Ok(r) => r,
        Err(e) => return Err(wrap_err(e)),
    };

    let mut ordered = runs.clone();
    ordered.sort_unstable();
    let expected_start = (location as u64) * (cluster as u64);
    if runs[0].0 != expected_start
        || ordered
            .windows(2)
            .any(|w| w[0].0 + w[0].1 > w[1].0)
    {
        return Err(wrap_err(MftError::Unsupported(strings.ntfs_overlap.clone())));
    }

    Ok(VolumeMftHandle {
        handle,
        sector,
        cluster,
        record_size,
        length,
        start_lcn: location,
        clusters,
        serial,
        runs,
    })
}

pub fn fix_record(raw: &[u8], sector: u32, strings: &EngineStrings) -> Result<Vec<u8>, MftError> {
    if raw.len() < 42 || &raw[0..4] != b"FILE" {
        return Err(MftError::Unsupported(strings.ntfs_bad_magic.clone()));
    }
    let offset = u16::from_le_bytes([raw[4], raw[5]]) as usize;
    let count = u16::from_le_bytes([raw[6], raw[7]]) as usize;
    if count < 2
        || offset < 8
        || offset + 2 * count > raw.len()
        || raw.len() % (count - 1) != 0
    {
        return Err(MftError::Unsupported(strings.ntfs_bad_usa.clone()));
    }
    let stride = raw.len() / (count - 1);
    if stride != 512 && stride != sector as usize {
        return Err(MftError::Unsupported(strings.ntfs_bad_stride.clone()));
    }
    let mut fixed = raw.to_vec();
    let seq = &raw[offset..offset + 2];
    for index in 1..count {
        let end = index * stride;
        if &raw[end - 2..end] != seq {
            return Err(MftError::Unsupported(strings.ntfs_inconsistent.clone()));
        }
        let start = offset + 2 * index;
        fixed[end - 2..end].copy_from_slice(&raw[start..start + 2]);
    }
    Ok(fixed)
}

fn resident_slice<'a>(attr: &'a [u8], strings: &EngineStrings) -> Result<&'a [u8], MftError> {
    if attr.len() < 24 {
        return Err(MftError::Unsupported(strings.ntfs_bad_resident.clone()));
    }
    let size = u32::from_le_bytes(attr[16..20].try_into().unwrap()) as usize;
    let offset = u16::from_le_bytes([attr[20], attr[21]]) as usize;
    if offset < 24 || offset > attr.len() || size > attr.len() - offset {
        return Err(MftError::Unsupported(strings.ntfs_bad_resident.clone()));
    }
    Ok(&attr[offset..offset + size])
}

pub fn parse_data_runs_segment(
    attr: &[u8],
    clusters: i64,
    cluster_size: u64,
    strings: &EngineStrings,
) -> Result<(u64, u64, Vec<(u64, u64)>), MftError> {
    if attr.len() < 64 {
        return Err(MftError::Unsupported(strings.ntfs_bad_data_form.clone()));
    }
    let form = attr[8];
    let comp = u16::from_le_bytes([attr[12], attr[13]]);
    if form != 1 || comp != 0 {
        return Err(MftError::Unsupported(strings.ntfs_bad_data_form.clone()));
    }
    let first = u64::from_le_bytes(attr[16..24].try_into().unwrap());
    let last = u64::from_le_bytes(attr[24..32].try_into().unwrap());
    let mut cursor = u16::from_le_bytes([attr[32], attr[33]]) as usize;
    if last < first || cursor < 64 || cursor >= attr.len() {
        return Err(MftError::Unsupported(strings.ntfs_bad_data_start.clone()));
    }
    let mut lcn: i64 = 0;
    let mut covered: u64 = 0;
    let expected_vcns = last - first + 1;
    let mut extents = Vec::new();
    while cursor < attr.len() && attr[cursor] != 0 {
        let header = attr[cursor];
        cursor += 1;
        let width = (header & 15) as usize;
        let delta = (header >> 4) as usize;
        if width == 0
            || width > 8
            || delta == 0
            || delta > 8
            || cursor + width + delta > attr.len()
        {
            return Err(MftError::Unsupported(strings.ntfs_bad_data_layout.clone()));
        }
        let mut count_bytes = [0u8; 8];
        count_bytes[..width].copy_from_slice(&attr[cursor..cursor + width]);
        let count = u64::from_le_bytes(count_bytes);
        cursor += width;

        let sign = if (attr[cursor + delta - 1] & 0x80) != 0 {
            0xFF
        } else {
            0x00
        };
        let mut delta_bytes = [sign; 8];
        delta_bytes[..delta].copy_from_slice(&attr[cursor..cursor + delta]);
        lcn += i64::from_le_bytes(delta_bytes);
        cursor += delta;

        if count == 0
            || lcn <= 0
            || (lcn as i128 + count as i128) > (clusters as i128)
            || covered + count > expected_vcns
        {
            return Err(MftError::Unsupported(strings.ntfs_data_oob.clone()));
        }
        extents.push((lcn as u64 * cluster_size, count * cluster_size));
        covered += count;
    }
    if cursor >= attr.len() || covered != expected_vcns {
        return Err(MftError::Unsupported(strings.ntfs_need_extents.clone()));
    }
    Ok((first, last, extents))
}

pub fn parse_attribute_list_data_records(
    val: &[u8],
    strings: &EngineStrings,
) -> Result<Vec<u64>, MftError> {
    let mut off = 0usize;
    let mut refs = Vec::new();
    while off + 4 <= val.len() {
        if off + 26 > val.len() {
            return Err(MftError::Unsupported(strings.ntfs_bad_attr_bounds.clone()));
        }
        let attr_type = u32::from_le_bytes(val[off..off + 4].try_into().unwrap());
        let entry_len = u16::from_le_bytes([val[off + 4], val[off + 5]]) as usize;
        let name_len = val[off + 6];
        if entry_len < 26 || off + entry_len > val.len() {
            return Err(MftError::Unsupported(strings.ntfs_bad_attr_len.clone()));
        }
        if attr_type == 0x80 && name_len == 0 {
            let rec_ref = u64::from_le_bytes(val[off + 16..off + 24].try_into().unwrap());
            let rec_num = rec_ref & REF_MASK;
            if rec_num != 0 && !refs.contains(&rec_num) {
                refs.push(rec_num);
            }
        }
        off += entry_len;
    }
    Ok(refs)
}

pub fn stitch_mft_run_segments(
    mut segments: Vec<(u64, u64, Vec<(u64, u64)>)>,
    cluster_size: u64,
    valid_length: u64,
    strings: &EngineStrings,
) -> Result<Vec<(u64, u64)>, MftError> {
    if segments.is_empty() {
        return Err(MftError::Unsupported(strings.ntfs_no_data.clone()));
    }
    segments.sort_unstable_by_key(|s| s.0);
    if segments[0].0 != 0 {
        return Err(MftError::Unsupported(strings.ntfs_bad_data_start.clone()));
    }
    let mut expected_next = 0u64;
    let mut total_clusters = 0u64;
    let mut all_runs = Vec::new();
    for (first, last, runs) in segments {
        if first != expected_next {
            return Err(MftError::Unsupported(strings.ntfs_need_extents.clone()));
        }
        total_clusters += last - first + 1;
        expected_next = last + 1;
        all_runs.extend(runs);
    }
    if total_clusters * cluster_size < valid_length {
        return Err(MftError::Unsupported(strings.ntfs_need_extents.clone()));
    }
    Ok(all_runs)
}

fn collect_record_data_segments_and_attr_list(
    fixed: &[u8],
    clusters: i64,
    cluster_size: u64,
    strings: &EngineStrings,
) -> Result<(Vec<(u64, u64, Vec<(u64, u64)>)>, Option<Vec<u64>>), MftError> {
    let mut offset = u16::from_le_bytes([fixed[20], fixed[21]]) as usize;
    let used = u32::from_le_bytes(fixed[24..28].try_into().unwrap()) as usize;
    if offset < 24 || offset >= used || used > fixed.len() {
        return Err(MftError::Unsupported(strings.ntfs_bad_attr_bounds.clone()));
    }
    let mut segments = Vec::new();
    let mut ext_records = None;
    while offset + 4 <= used {
        let kind = u32::from_le_bytes(fixed[offset..offset + 4].try_into().unwrap());
        if kind == 0xFFFF_FFFF {
            break;
        }
        if offset + 16 > used {
            return Err(MftError::Unsupported(strings.ntfs_bad_attr_header.clone()));
        }
        let length = u32::from_le_bytes(fixed[offset + 4..offset + 8].try_into().unwrap()) as usize;
        let form = fixed[offset + 8];
        let name_len = fixed[offset + 9];
        if form > 1
            || length < if form != 0 { 64 } else { 24 }
            || length % 8 != 0
            || offset + length > used
        {
            return Err(MftError::Unsupported(strings.ntfs_bad_attr_len.clone()));
        }
        let attr = &fixed[offset..offset + length];
        if kind == 0x20 && form == 0 {
            let val = resident_slice(attr, strings)?;
            ext_records = Some(parse_attribute_list_data_records(val, strings)?);
        } else if kind == 0x80 && name_len == 0 {
            segments.push(parse_data_runs_segment(attr, clusters, cluster_size, strings)?);
        }
        offset += length;
    }
    Ok((segments, ext_records))
}

#[cfg(test)]
pub fn parse_mft_runs(
    fixed: &[u8],
    clusters: i64,
    cluster_size: u64,
    valid_length: u64,
    strings: &EngineStrings,
) -> Result<Vec<(u64, u64)>, MftError> {
    let (segments, _) =
        collect_record_data_segments_and_attr_list(fixed, clusters, cluster_size, strings)?;
    if segments.is_empty() {
        return Err(MftError::Unsupported(strings.ntfs_no_data.clone()));
    }
    stitch_mft_run_segments(segments, cluster_size, valid_length, strings)
}

fn resolve_mft_runs(
    handle: HANDLE,
    sector: u32,
    clusters: i64,
    cluster_size: u64,
    record_size: usize,
    valid_length: u64,
    first_fixed: &[u8],
    aligned: &mut AlignedBuf,
    strings: &EngineStrings,
) -> Result<Vec<(u64, u64)>, MftError> {
    let (mut segments, ext_records) =
        collect_record_data_segments_and_attr_list(first_fixed, clusters, cluster_size, strings)?;
    if segments.is_empty() {
        return Err(MftError::Unsupported(strings.ntfs_no_data.clone()));
    }
    if let Some(ext_nums) = ext_records {
        // Bootstrap runs from Record 0 cover low extension MFT records.
        let base_runs: Vec<(u64, u64)> = segments
            .iter()
            .find(|s| s.0 == 0)
            .map(|s| s.2.clone())
            .ok_or_else(|| MftError::Unsupported(strings.ntfs_bad_data_start.clone()))?;
        let volume_bytes = (clusters as u64) * cluster_size;
        for rec_num in ext_nums {
            let need_off = rec_num * (record_size as u64);
            let mut run_logical = 0u64;
            let mut raw_ext = Vec::with_capacity(record_size);
            let mut pos = need_off;
            let mut rem = record_size;
            for &(phys_start, run_len) in &base_runs {
                let run_end = run_logical + run_len;
                if pos < run_end && rem > 0 {
                    let into = pos - run_logical;
                    let take = (rem as u64).min(run_len - into) as usize;
                    let slice = read_volume_at(
                        handle,
                        sector,
                        volume_bytes,
                        aligned,
                        phys_start + into,
                        take,
                        strings,
                    )?;
                    raw_ext.extend_from_slice(slice);
                    pos += take as u64;
                    rem -= take;
                }
                run_logical = run_end;
                if rem == 0 {
                    break;
                }
            }
            if raw_ext.len() != record_size {
                return Err(MftError::Unsupported(strings.ntfs_need_extents.clone()));
            }
            let fixed_ext = fix_record(&raw_ext, sector, strings)?;
            let (ext_segs, _) =
                collect_record_data_segments_and_attr_list(&fixed_ext, clusters, cluster_size, strings)?;
            segments.extend(ext_segs);
        }
    }
    stitch_mft_run_segments(segments, cluster_size, valid_length, strings)
}

#[derive(Debug, Clone)]
pub struct ParsedName {
    pub parent_ref: u64,
    pub ns: u8,
    pub name: String,
    pub invalid_utf16: bool,
}

#[derive(Debug, Clone)]
pub struct ParsedRecord {
    pub reference: u64,
    pub base_ref: u64,
    pub block: i32,
    pub directory: bool,
    pub names: Vec<ParsedName>,
    pub size: Option<i64>,
    pub times: Option<(i64, i64, u32)>,
    pub reparse: bool,
    pub split: bool,
    pub tag: u32,
    pub has_ea: bool,
}

pub fn parse_raw_record(
    raw: &[u8],
    sector: u32,
    number: u64,
    block: i32,
    strings: &EngineStrings,
) -> Result<Option<ParsedRecord>, MftError> {
    if raw.len() < 42 {
        return Err(MftError::Unsupported(strings.ntfs_bad_magic.clone()));
    }
    if &raw[0..4] == b"\0\0\0\0" || (&raw[0..4] == b"FILE" && (raw[22] & 1) == 0) {
        return Ok(None);
    }
    let fixed = fix_record(raw, sector, strings)?;
    let sequence = u16::from_le_bytes([fixed[16], fixed[17]]) as u64;
    if sequence == 0 {
        return Err(MftError::Unsupported(strings.ntfs_no_seq.clone()));
    }
    let base_ref = u64::from_le_bytes(fixed[32..40].try_into().unwrap());
    let directory = (fixed[22] & 2) != 0;
    let reference = number | (sequence << 48);

    let mut rec = ParsedRecord {
        reference,
        base_ref,
        block,
        directory,
        names: Vec::new(),
        size: None,
        times: None,
        reparse: false,
        split: false,
        tag: 0,
        has_ea: false,
    };

    let mut offset = u16::from_le_bytes([fixed[20], fixed[21]]) as usize;
    let used = u32::from_le_bytes(fixed[24..28].try_into().unwrap()) as usize;
    if offset < 24 || offset >= used || used > fixed.len() {
        return Err(MftError::Unsupported(strings.ntfs_bad_attr_bounds.clone()));
    }

    while offset + 4 <= used {
        let kind = u32::from_le_bytes(fixed[offset..offset + 4].try_into().unwrap());
        if kind == 0xFFFF_FFFF {
            return Ok(Some(rec));
        }
        if offset + 16 > used {
            return Err(MftError::Unsupported(strings.ntfs_bad_attr_header.clone()));
        }
        let length = u32::from_le_bytes(fixed[offset + 4..offset + 8].try_into().unwrap()) as usize;
        let form = fixed[offset + 8];
        let named = fixed[offset + 9];
        if form > 1
            || length < if form != 0 { 64 } else { 24 }
            || length % 8 != 0
            || offset + length > used
        {
            return Err(MftError::Unsupported(strings.ntfs_bad_attr_len.clone()));
        }
        let attr = &fixed[offset..offset + length];
        if kind == 0x10 && form == 0 {
            let val = resident_slice(attr, strings)?;
            if val.len() < 36 {
                return Err(MftError::Unsupported(strings.ntfs_bad_times.clone()));
            }
            let creation = u64::from_le_bytes(val[0..8].try_into().unwrap());
            let modified = u64::from_le_bytes(val[8..16].try_into().unwrap());
            let attrs = u32::from_le_bytes(val[32..36].try_into().unwrap());
            rec.times = Some((filetime_to_ns(creation), filetime_to_ns(modified), attrs));
        } else if kind == 0x20 {
            rec.split = true;
        } else if kind == 0x30 && form == 0 {
            let val = resident_slice(attr, strings)?;
            if val.len() < 66 {
                return Err(MftError::Unsupported(strings.ntfs_bad_name.clone()));
            }
            let name_len = val[64] as usize;
            let ns = val[65];
            if 66 + name_len * 2 > val.len() || ns > 3 {
                return Err(MftError::Unsupported(strings.ntfs_bad_name.clone()));
            }
            let parent_ref = u64::from_le_bytes(val[0..8].try_into().unwrap());
            let utf16_bytes = &val[66..66 + name_len * 2];
            let units: Vec<u16> = utf16_bytes
                .chunks_exact(2)
                .map(|c| u16::from_le_bytes([c[0], c[1]]))
                .collect();
            let (name, invalid_utf16) = match String::from_utf16(&units) {
                Ok(s) => (s, false),
                Err(_) => (String::from_utf16_lossy(&units), true),
            };
            rec.names.push(ParsedName {
                parent_ref,
                ns,
                name,
                invalid_utf16,
            });
        } else if kind == 0x80 && named == 0 {
            if form == 0 {
                rec.size = Some(resident_slice(attr, strings)?.len() as i64);
            } else {
                let first_vcn = u64::from_le_bytes(attr[16..24].try_into().unwrap());
                if first_vcn == 0 {
                    let sz = i64::from_le_bytes(attr[48..56].try_into().unwrap());
                    if sz < 0 || sz > (1i64 << 50) {
                        return Err(MftError::Unsupported(strings.ntfs_bad_size.clone()));
                    }
                    rec.size = Some(sz);
                }
            }
        } else if kind == 0xD0 || kind == 0xE0 {
            rec.has_ea = true;
        } else if kind == 0xC0 {
            rec.reparse = true;
            if form == 0 {
                let val = resident_slice(attr, strings)?;
                rec.tag = if val.len() >= 4 {
                    u32::from_le_bytes(val[0..4].try_into().unwrap())
                } else {
                    0
                };
            }
        }
        offset += length;
    }
    Err(MftError::Unsupported(strings.ntfs_no_attr_end.clone()))
}

pub fn decode_block(
    block_data: &[u8],
    sector: u32,
    record_size: usize,
    start_num: u64,
    block_idx: i32,
    strings: &EngineStrings,
) -> Result<Vec<ParsedRecord>, MftError> {
    let mut out = Vec::with_capacity(block_data.len() / record_size);
    for (i, chunk) in block_data.chunks_exact(record_size).enumerate() {
        let num = start_num + i as u64;
        if num == ROOT_RECORD || num >= 16 {
            if let Some(rec) = parse_raw_record(chunk, sector, num, block_idx, strings)? {
                out.push(rec);
            }
        }
    }
    Ok(out)
}

pub fn is_safe_filename(name: &str, invalid_utf16: bool) -> bool {
    if invalid_utf16 || name.is_empty() || name.ends_with('.') || name.ends_with(' ') {
        return false;
    }
    if name.is_ascii() {
        for &b in name.as_bytes() {
            if b <= 0x1F || matches!(b, b'\\' | b'/' | b':' | b'*' | b'?' | b'"' | b'<' | b'>' | b'|') {
                return false;
            }
        }
        let stem = name.split_once('.').map(|(a, _)| a).unwrap_or(name).trim_end();
        if stem.len() <= 7 {
            let mut up = [0u8; 7];
            for (i, &b) in stem.as_bytes().iter().enumerate() {
                up[i] = b.to_ascii_uppercase();
            }
            let s = &up[..stem.len()];
            return !matches!(
                s,
                b"CON"
                    | b"PRN"
                    | b"AUX"
                    | b"NUL"
                    | b"CONIN$"
                    | b"CONOUT$"
                    | b"COM1"
                    | b"COM2"
                    | b"COM3"
                    | b"COM4"
                    | b"COM5"
                    | b"COM6"
                    | b"COM7"
                    | b"COM8"
                    | b"COM9"
                    | b"LPT1"
                    | b"LPT2"
                    | b"LPT3"
                    | b"LPT4"
                    | b"LPT5"
                    | b"LPT6"
                    | b"LPT7"
                    | b"LPT8"
                    | b"LPT9"
            );
        }
        return true;
    }
    for ch in name.chars() {
        let code = ch as u32;
        if code <= 0x1F || matches!(ch, '\\' | '/' | ':' | '*' | '?' | '"' | '<' | '>' | '|') {
            return false;
        }
    }
    let stem = name.split_once('.').map(|(a, _)| a).unwrap_or(name).trim_end();
    let up = stem.to_uppercase();
    !matches!(
        up.as_str(),
        "CON"
            | "PRN"
            | "AUX"
            | "NUL"
            | "CONIN$"
            | "CONOUT$"
            | "COM1"
            | "COM2"
            | "COM3"
            | "COM4"
            | "COM5"
            | "COM6"
            | "COM7"
            | "COM8"
            | "COM9"
            | "LPT1"
            | "LPT2"
            | "LPT3"
            | "LPT4"
            | "LPT5"
            | "LPT6"
            | "LPT7"
            | "LPT8"
            | "LPT9"
            | "COM¹"
            | "COM²"
            | "COM³"
            | "LPT¹"
            | "LPT²"
            | "LPT³"
    )
}

pub struct ParsedVolumeData {
    pub serial: u64,
    pub sector: u32,
    pub record_size: u32,
    pub start_lcn: i64,
    pub length: i64,
    pub read_bytes: u64,
    pub read_seconds: f64,
    pub block_digests: Vec<[u8; 16]>,
    pub parsed_blocks: Vec<(u32, Vec<ParsedRecord>)>,
    pub hits: usize,
    pub misses: usize,
    /// Wall-clock time (Unix ns) when the sequential MFT read finished: the snapshot time of `block_digests`.
    pub read_end_ns: i64,
}

/// Largest number of whole cache blocks that fit in one `read_volume_at` request.
pub fn max_blocks_per_read(block_bytes: u64) -> u32 {
    ((BLOCK_CHUNK as u64 / block_bytes.max(1)).max(1)).min(u32::MAX as u64) as u32
}

/// Groups sorted, de-duplicated block indices into `(first, count)` runs of consecutive indices,
/// each at most `max_per_run` long. The number of runs is the number of read requests.
pub fn coalesce_block_runs(sorted: &[u32], max_per_run: u32) -> Vec<(u32, u32)> {
    let max_per_run = max_per_run.max(1);
    let mut out: Vec<(u32, u32)> = Vec::new();
    for &b in sorted {
        match out.last_mut() {
            Some((first, count)) if *first as u64 + *count as u64 == b as u64 && *count < max_per_run => {
                *count += 1;
            }
            _ => out.push((b, 1)),
        }
    }
    out
}

pub fn read_mft_blocks_batch(
    vol: &VolumeMftHandle,
    block_indices: &[u32],
    strings: &EngineStrings,
) -> Result<Vec<(u32, Vec<ParsedRecord>)>, MftError> {
    if block_indices.is_empty() {
        return Ok(Vec::new());
    }
    let mut sorted: Vec<u32> = block_indices.to_vec();
    sorted.sort_unstable();
    sorted.dedup();

    let record_size = vol.record_size as u64;
    let block_bytes = record_size * (RECORDS_PER_BLOCK as u64);
    let align = vol.sector.max(4096) as usize;
    let mut aligned = AlignedBuf::new(BLOCK_CHUNK, align);
    let volume_bytes = (vol.clusters as u64) * (vol.cluster as u64);

    let mut run_idx: usize = 0;
    let mut run_logical_pos: u64 = 0;
    let mut raw_blocks: Vec<(u32, u64, Vec<u8>)> = Vec::with_capacity(sorted.len());

    // Adjacent block indices are read with one request (up to BLOCK_CHUNK bytes) instead of one
    // ReadFile per block: fewer syscalls, and far fewer seeks on spinning disks.
    for (first_blk, count) in coalesce_block_runs(&sorted, max_blocks_per_read(block_bytes)) {
        let logical_start = (first_blk as u64) * block_bytes;
        let last_start = ((first_blk + count - 1) as u64) * block_bytes;
        if last_start >= vol.length {
            return Err(MftError::Unsupported(strings.ntfs_incomplete.clone()));
        }
        let want_len = ((vol.length - logical_start).min(block_bytes * count as u64)) as usize;

        while run_idx < vol.runs.len() && run_logical_pos + vol.runs[run_idx].1 <= logical_start {
            run_logical_pos += vol.runs[run_idx].1;
            run_idx += 1;
        }

        let mut raw = Vec::with_capacity(want_len);
        let mut need_off = logical_start;
        let mut remaining = want_len;
        let mut cur_idx = run_idx;
        let mut cur_pos = run_logical_pos;

        while cur_idx < vol.runs.len() && remaining > 0 {
            let (phys_start, run_len) = vol.runs[cur_idx];
            let run_end = cur_pos + run_len;
            if need_off < run_end {
                let into_run = need_off - cur_pos;
                let take = (remaining as u64).min(run_len - into_run) as usize;
                let slice = read_volume_at(
                    vol.handle,
                    vol.sector,
                    volume_bytes,
                    &mut aligned,
                    phys_start + into_run,
                    take,
                    strings,
                )?;
                raw.extend_from_slice(slice);
                need_off += take as u64;
                remaining -= take;
            }
            cur_pos = run_end;
            cur_idx += 1;
        }
        if raw.len() != want_len {
            return Err(MftError::Unsupported(strings.ntfs_incomplete.clone()));
        }
        for (i, piece) in raw.chunks(block_bytes as usize).enumerate() {
            let blk_idx = first_blk + i as u32;
            let start_num = (blk_idx as u64) * (RECORDS_PER_BLOCK as u64);
            raw_blocks.push((blk_idx, start_num, piece.to_vec()));
        }
    }

    let sector = vol.sector;
    let rec_sz = vol.record_size as usize;
    raw_blocks
        .into_par_iter()
        .map(|(blk_idx, start_num, raw)| {
            decode_block(&raw, sector, rec_sz, start_num, blk_idx as i32, strings)
                .map(|recs| (blk_idx, recs))
        })
        .collect()
}

pub fn read_and_parse_mft(
    root: &str,
    vol: &VolumeMftHandle,
    prev_digests: Option<&[[u8; 16]]>,
    forced_blocks: Option<&HashSet<u32>>,
    cancel: &AtomicBool,
    emitter: &Emitter,
    strings: &EngineStrings,
) -> Result<ParsedVolumeData, MftError> {
    let total_records = vol.length / (vol.record_size as u64);
    let sector = vol.sector;
    let record_size = vol.record_size as usize;
    let block_bytes = record_size * RECORDS_PER_BLOCK;
    let num_blocks = ((total_records + RECORDS_PER_BLOCK as u64 - 1) / RECORDS_PER_BLOCK as u64) as usize;
    let volume_bytes = (vol.clusters as u64) * (vol.cluster as u64);

    let (tx, rx) = sync_channel::<(u32, u64, Vec<u8>)>(8);
    let cancel_worker = cancel;

    let worker_handle = std::thread::scope(|scope| {
        let collector = scope.spawn(move || -> Result<(Vec<(u32, [u8; 16], Option<Vec<ParsedRecord>>)>, usize, usize), MftError> {
            let mut results: Vec<(u32, [u8; 16], Option<Vec<ParsedRecord>>)> =
                Vec::with_capacity(num_blocks);
            let mut hits = 0usize;
            let mut misses = 0usize;
            while let Ok((first_blk, first_start, chunk)) = rx.recv() {
                if cancel_worker.load(Ordering::Relaxed) {
                    return Err(MftError::Cancelled);
                }
                let batch_out: Result<Vec<(u32, [u8; 16], Option<Vec<ParsedRecord>>)>, MftError> =
                    chunk
                        .par_chunks(block_bytes)
                        .enumerate()
                        .map(|(i, bytes)| {
                            let blk_idx = first_blk + i as u32;
                            let start_num = first_start + (i * RECORDS_PER_BLOCK) as u64;
                            let hash = blake3::hash(bytes);
                            let digest: [u8; 16] = hash.as_bytes()[..16].try_into().unwrap();
                            let hit = if let Some(prev) = prev_digests {
                                prev.get(blk_idx as usize) == Some(&digest)
                                    && !forced_blocks.map_or(false, |s| s.contains(&blk_idx))
                            } else {
                                false
                            };
                            if hit {
                                Ok((blk_idx, digest, None))
                            } else {
                                let recs = decode_block(
                                    bytes,
                                    sector,
                                    record_size,
                                    start_num,
                                    blk_idx as i32,
                                    strings,
                                )?;
                                Ok((blk_idx, digest, Some(recs)))
                            }
                        })
                        .collect();
                let items = batch_out?;
                for item in items {
                    if item.2.is_some() {
                        misses += 1;
                    } else {
                        hits += 1;
                    }
                    results.push(item);
                }
            }
            Ok((results, hits, misses))
        });

        let mut aligned = AlignedBuf::new(BLOCK_CHUNK, vol.sector.max(4096) as usize);
        let mut processed: u64 = 0;
        let mut read_bytes: u64 = 0;
        let mut read_seconds: f64 = 0.0;
        let mut tail: Vec<u8> = Vec::new();
        let mut blk_idx: u32 = 0;
        let mut start_num: u64 = 0;
        let mut last_progress = Instant::now();

        let read_res: Result<(), MftError> = (|| {
            for &(mut offset, extent_size) in &vol.runs {
                let mut remaining = extent_size.min(vol.length - processed);
                while remaining > 0 {
                    if cancel.load(Ordering::Relaxed) {
                        return Err(MftError::Cancelled);
                    }
                    let chunk = (remaining as usize).min(BLOCK_CHUNK);
                    let t0 = Instant::now();
                    let raw = read_volume_at(
                        vol.handle,
                        vol.sector,
                        volume_bytes,
                        &mut aligned,
                        offset,
                        chunk,
                        strings,
                    )?;
                    read_seconds += t0.elapsed().as_secs_f64();
                    read_bytes += raw.len() as u64;

                    let mut data = if tail.is_empty() {
                        raw.to_vec()
                    } else {
                        let mut v = Vec::with_capacity(tail.len() + raw.len());
                        v.extend_from_slice(&tail);
                        v.extend_from_slice(raw);
                        tail.clear();
                        v
                    };

                    let full = (data.len() / block_bytes) * block_bytes;
                    if full < data.len() {
                        tail.extend_from_slice(&data[full..]);
                        data.truncate(full);
                    }
                    if full > 0 {
                        let chunk_blocks = (full / block_bytes) as u32;
                        if tx.send((blk_idx, start_num, data)).is_err() {
                            return Err(MftError::Cancelled);
                        }
                        blk_idx += chunk_blocks;
                        start_num += (chunk_blocks as u64) * (RECORDS_PER_BLOCK as u64);
                    }

                    offset += chunk as u64;
                    remaining -= chunk as u64;
                    processed += chunk as u64;

                    let now = Instant::now();
                    if now.duration_since(last_progress) >= Duration::from_millis(350) {
                        last_progress = now;
                        let approx_done = (processed / (record_size as u64)).min(total_records);
                        emitter.mft_progress(root, approx_done, total_records);
                    }
                }
                if processed >= vol.length {
                    break;
                }
            }
            if cancel.load(Ordering::Relaxed) {
                return Err(MftError::Cancelled);
            }
            if !tail.is_empty() && tail.len() % record_size == 0 {
                let tail_recs = (tail.len() / record_size) as u64;
                if tx.send((blk_idx, start_num, std::mem::take(&mut tail))).is_err() {
                    return Err(MftError::Cancelled);
                }
                start_num += tail_recs;
            }
            if processed != vol.length || !tail.is_empty() || start_num != total_records {
                return Err(MftError::Unsupported(strings.ntfs_incomplete.clone()));
            }
            emitter.mft_progress(root, total_records, total_records);
            Ok(())
        })();

        drop(tx);
        let col_res = collector.join().unwrap();
        match (read_res, col_res) {
            (Err(e), _) => Err(e),
            (Ok(()), Err(e)) => Err(e),
            (Ok(()), Ok((mut blocks, hits, misses))) => {
                blocks.sort_unstable_by_key(|b| b.0);
                let mut block_digests = Vec::with_capacity(blocks.len());
                let mut parsed_blocks = Vec::new();
                for (b_idx, digest, opt_recs) in blocks {
                    block_digests.push(digest);
                    if let Some(recs) = opt_recs {
                        parsed_blocks.push((b_idx, recs));
                    }
                }
                Ok(ParsedVolumeData {
                    serial: vol.serial,
                    sector: vol.sector,
                    record_size: vol.record_size,
                    start_lcn: vol.start_lcn,
                    length: vol.length as i64,
                    read_bytes,
                    read_seconds,
                    block_digests,
                    parsed_blocks,
                    hits,
                    misses,
                    read_end_ns: unix_now_ns(),
                })
            }
        }
    });

    worker_handle
}

#[derive(Debug, Clone)]
pub struct ChildEntry {
    pub name: String,
    pub reference: u64,
    pub is_dir: bool,
    pub size: i64,
    pub mtime: i64,
    pub ctime: i64,
    pub attrs: u32,
    pub reparse_tag: u32,
    pub block: i32,
}

const NONE_IDX: u32 = u32::MAX;

struct ArenaRef<'a> {
    entries: &'a [ChildEntry],
    next_sibling: &'a [u32],
    first_child: &'a HashMap<u64, u32>,
}

enum DirChild<'a> {
    Single(u32),
    Conflict {
        name: &'a str,
        refs: Vec<u64>,
        blocks: Vec<i32>,
    },
}

fn collect_dir_children<'a>(
    parent_ref: u64,
    arena: &'a ArenaRef<'a>,
    idx_scratch: &mut Vec<u32>,
    skip_flags: &mut Vec<bool>,
    name_map: &mut HashMap<&'a str, usize>,
    out: &mut Vec<DirChild<'a>>,
) {
    idx_scratch.clear();
    out.clear();
    let mut cur = arena.first_child.get(&parent_ref).copied().unwrap_or(NONE_IDX);
    while cur != NONE_IDX {
        idx_scratch.push(cur);
        cur = arena.next_sibling[cur as usize];
    }
    if idx_scratch.is_empty() {
        return;
    }
    if idx_scratch.len() == 1 {
        out.push(DirChild::Single(idx_scratch[0]));
        return;
    }
    idx_scratch.reverse();
    skip_flags.clear();
    skip_flags.resize(idx_scratch.len(), false);

    if idx_scratch.len() <= 12 {
        for i in 0..idx_scratch.len() {
            if skip_flags[i] {
                continue;
            }
            let ei = &arena.entries[idx_scratch[i] as usize];
            let mut dup_refs: Option<Vec<u64>> = None;
            let mut dup_blocks: Option<Vec<i32>> = None;
            for j in (i + 1)..idx_scratch.len() {
                let ej = &arena.entries[idx_scratch[j] as usize];
                if ei.name == ej.name {
                    skip_flags[j] = true;
                    let refs = dup_refs.get_or_insert_with(|| vec![ei.reference]);
                    if !refs.contains(&ej.reference) {
                        refs.push(ej.reference);
                    }
                    let blks = dup_blocks.get_or_insert_with(|| vec![ei.block]);
                    blks.push(ej.block);
                }
            }
            if let (Some(refs), Some(blocks)) = (dup_refs, dup_blocks) {
                skip_flags[i] = true;
                out.push(DirChild::Conflict {
                    name: ei.name.as_str(),
                    refs,
                    blocks,
                });
            } else {
                out.push(DirChild::Single(idx_scratch[i]));
            }
        }
        return;
    }

    name_map.clear();
    let mut conflict_idx_for: HashMap<&'a str, usize> = HashMap::new();
    for (pos, &entry_idx) in idx_scratch.iter().enumerate() {
        let e = &arena.entries[entry_idx as usize];
        if let Some(&first_pos) = name_map.get(e.name.as_str()) {
            skip_flags[pos] = true;
            if !skip_flags[first_pos] {
                skip_flags[first_pos] = true;
                let first_e = &arena.entries[idx_scratch[first_pos] as usize];
                let out_pos = first_pos;
                out[out_pos] = DirChild::Conflict {
                    name: first_e.name.as_str(),
                    refs: vec![first_e.reference, e.reference],
                    blocks: vec![first_e.block, e.block],
                };
                conflict_idx_for.insert(first_e.name.as_str(), out_pos);
            } else if let Some(&out_pos) = conflict_idx_for.get(e.name.as_str()) {
                if let DirChild::Conflict { refs, blocks, .. } = &mut out[out_pos] {
                    if !refs.contains(&e.reference) {
                        refs.push(e.reference);
                    }
                    blocks.push(e.block);
                }
            }
        } else {
            name_map.insert(e.name.as_str(), out.len());
            out.push(DirChild::Single(entry_idx));
        }
    }
}

struct SubtreeSeed {
    parent_folder_idx: u32,
    parent_path: String,
    parent_ref: u64,
    entry_idx: u32,
    roots: InheritedRoots,
    orig_parts: Vec<String>,
    lower_parts: Vec<String>,
    depth: u16,
    is_downloads: bool,
}

struct SubtreeOutput {
    parent_folder_idx: u32,
    root_size: i64,
    root_count: i64,
    folders: Vec<FolderNode>,
    files: Vec<FileRow>,
    pool: StringPool,
    issues: Vec<IssueRow>,
    skipped: i64,
    skipped_by_block: HashMap<i32, i64>,
    conflict_blocks: Vec<i32>,
    age_sensitive: Vec<AgeSensitiveEntry>,
    dir_entries: Vec<CachedDirEntry>,
}

fn emit_conflict_issue(
    parent_path: &str,
    child_path: &str,
    parent_ref: u64,
    refs: &[u64],
    blocks: &[i32],
    root: &str,
    name: &str,
    config: &ScanConfig,
    emitter: &Emitter,
    issues: &mut Vec<IssueRow>,
    skipped: &mut i64,
    skipped_by_block: &mut HashMap<i32, i64>,
    conflict_blocks: &mut Vec<i32>,
) {
    if config.trace || config.conflict_trace {
        if refs.len() >= 2 {
            emitter.emit(
                "mft_name_conflict",
                json!({
                    "root": root,
                    "parent": parent_ref,
                    "name": name,
                    "first_reference": refs[0],
                    "second_reference": refs[1],
                }),
            );
        }
        let outcome = resolve_conflict_outcome(parent_path, child_path, parent_ref, refs);
        emitter.emit(
            "mft_name_resolution",
            json!({
                "path": child_path,
                "parent": parent_ref,
                "candidates": refs,
                "live_reference": outcome.1,
                "outcome": outcome.0,
                "action": "skip",
            }),
        );
    }
    let lead_blk = blocks.first().copied().unwrap_or(-1);
    for &b in blocks {
        conflict_blocks.push(b);
    }
    *skipped += 1;
    *skipped_by_block.entry(lead_blk).or_insert(0) += 1;
    if issues.len() < MAX_ISSUES {
        issues.push(IssueRow {
            path: child_path.to_string(),
            reason: config.strings.conflict_skipped.clone(),
            block: lead_blk,
        });
    }
}

fn process_subtree(
    seed: SubtreeSeed,
    root: &str,
    arena: &ArenaRef<'_>,
    classifier: &Classifier,
    exclusions: &HashSet<String>,
    excluded_names: &HashSet<String>,
    config: &ScanConfig,
    cancel: &AtomicBool,
    emitter: &Emitter,
    prog_files: &AtomicI64,
    prog_bytes: &AtomicI64,
    prog_skipped: &AtomicI64,
    last_prog: &Mutex<Instant>,
) -> Result<SubtreeOutput, MftError> {
    struct Frame {
        folder_idx: u32,
        path: String,
        reference: u64,
        parent_ref: u64,
        name: String,
        mtime: i64,
        depth: u16,
        info: FolderInfo,
        direct_size: i64,
        direct_count: i64,
        child_items: Vec<u32>,
        cursor: usize,
    }

    let seed_entry = &arena.entries[seed.entry_idx as usize];
    let seed_path = join_win(&seed.parent_path, &seed_entry.name);
    let seed_lower = fast_to_lowercase(&seed_entry.name);
    let mut orig_parts = seed.orig_parts;
    let mut lower_parts = seed.lower_parts;
    orig_parts.push(seed_entry.name.clone());
    lower_parts.push(seed_lower);
    let seed_info =
        classifier.build_folder_info_with_roots(seed.roots, &orig_parts, &lower_parts);
    let seed_dl = seed.is_downloads || is_downloads_folder(&seed_info);

    let mut folders = Vec::with_capacity(256);
    folders.push(FolderNode {
        path: seed_path.clone(),
        parent: Some(seed.parent_path.clone()),
        size: 0,
        count: 0,
        depth: seed.depth,
        is_downloads: seed_dl,
    });
    let mut files = Vec::with_capacity(1024);
    let mut pool = StringPool::new();
    let mut issues = Vec::new();
    let mut skipped: i64 = 0;
    let mut skipped_by_block: HashMap<i32, i64> = HashMap::new();
    let mut conflict_blocks: Vec<i32> = Vec::new();
    let mut age_sensitive: Vec<AgeSensitiveEntry> = Vec::new();
    let mut dir_entries: Vec<CachedDirEntry> = Vec::with_capacity(256);

    let mut idx_scratch: Vec<u32> = Vec::new();
    let mut skip_flags: Vec<bool> = Vec::new();
    let mut name_map: HashMap<&str, usize> = HashMap::new();
    let mut dir_children: Vec<DirChild<'_>> = Vec::new();

    // Expand initial frame children cleanly
    let mut init_single_children = Vec::new();
    collect_dir_children(
        seed_entry.reference,
        arena,
        &mut idx_scratch,
        &mut skip_flags,
        &mut name_map,
        &mut dir_children,
    );
    for ch in dir_children.drain(..) {
        match ch {
            DirChild::Conflict { name, refs, blocks } => {
                let cp = join_win(&seed_path, name);
                emit_conflict_issue(
                    &seed_path,
                    &cp,
                    seed_entry.reference,
                    &refs,
                    &blocks,
                    root,
                    name,
                    config,
                    emitter,
                    &mut issues,
                    &mut skipped,
                    &mut skipped_by_block,
                    &mut conflict_blocks,
                );
                prog_skipped.fetch_add(1, Ordering::Relaxed);
            }
            DirChild::Single(idx) => init_single_children.push(idx),
        }
    }

    let mut stack = vec![Frame {
        folder_idx: 0,
        path: seed_path,
        reference: seed_entry.reference,
        parent_ref: seed.parent_ref,
        name: seed_entry.name.clone(),
        mtime: seed_entry.mtime,
        depth: seed.depth,
        info: seed_info,
        direct_size: 0,
        direct_count: 0,
        child_items: init_single_children,
        cursor: 0,
    }];
    let mut subtree_totals: Vec<(i64, i64, Option<u32>)> = vec![(0, 0, None)];
    let mut batch_files = 0i64;
    let mut batch_bytes = 0i64;

    while !stack.is_empty() {
        if cancel.load(Ordering::Relaxed) {
            return Err(MftError::Cancelled);
        }
        let last_i = stack.len() - 1;
        if stack[last_i].cursor >= stack[last_i].child_items.len() {
            let done = stack.pop().unwrap();
            if !stack.is_empty() {
                orig_parts.pop();
                lower_parts.pop();
            }
            let fi = done.folder_idx as usize;
            subtree_totals[fi].0 += done.direct_size;
            subtree_totals[fi].1 += done.direct_count;
            let (sub_sz, sub_cnt, pidx_opt) = subtree_totals[fi];
            folders[fi].size = sub_sz;
            folders[fi].count = sub_cnt;
            if let Some(pidx) = pidx_opt {
                subtree_totals[pidx as usize].0 += sub_sz;
                subtree_totals[pidx as usize].1 += sub_cnt;
            }
            dir_entries.push(CachedDirEntry {
                reference: done.reference,
                parent_ref: done.parent_ref,
                path: String::new(),
                parent_path: None,
                name: done.name,
                flags_unsafe: false,
                mtime_ns: done.mtime,
                direct_size: done.direct_size,
                direct_count: done.direct_count,
                excluded_or_managed: false,
            });
            continue;
        }

        let entry_idx = stack[last_i].child_items[stack[last_i].cursor];
        stack[last_i].cursor += 1;
        let entry = &arena.entries[entry_idx as usize];

        let parent_path = &stack[last_i].path;
        let parent_folder_idx = stack[last_i].folder_idx;
        let parent_ref = stack[last_i].reference;
        let lower_name = fast_to_lowercase(&entry.name);
        let child_path = join_win(parent_path, &entry.name);

        if lower_name == "$recycle.bin" || lower_name == "system volume information" {
            skipped += 1;
            *skipped_by_block.entry(entry.block).or_insert(0) += 1;
            prog_skipped.fetch_add(1, Ordering::Relaxed);
            if issues.len() < MAX_ISSUES {
                issues.push(IssueRow {
                    path: child_path.clone(),
                    reason: config.strings.win_managed.clone(),
                    block: entry.block,
                });
            }
            if entry.is_dir {
                dir_entries.push(CachedDirEntry {
                    reference: entry.reference,
                    parent_ref,
                    path: String::new(),
                    parent_path: None,
                    name: entry.name.clone(),
                    flags_unsafe: is_unsafe_attrs(entry.attrs, entry.reparse_tag),
                    mtime_ns: entry.mtime,
                    direct_size: 0,
                    direct_count: 0,
                    excluded_or_managed: false,
                });
            }
            continue;
        }
        if excluded_names.contains(&lower_name) && exclusions.contains(&normal_win_path(&child_path))
        {
            if entry.is_dir {
                dir_entries.push(CachedDirEntry {
                    reference: entry.reference,
                    parent_ref,
                    path: String::new(),
                    parent_path: None,
                    name: entry.name.clone(),
                    flags_unsafe: is_unsafe_attrs(entry.attrs, entry.reparse_tag),
                    mtime_ns: entry.mtime,
                    direct_size: 0,
                    direct_count: 0,
                    excluded_or_managed: false,
                });
            }
            continue;
        }

        let mut e_attrs = entry.attrs;
        let mut e_tag = entry.reparse_tag;
        let mut e_is_dir = entry.is_dir;
        let mut e_size = entry.size;
        let mut e_mtime = entry.mtime;
        let mut e_ctime = entry.ctime;

        if (e_attrs & 0x40000) != 0 && (e_attrs & (0x1000 | 0x400000)) == 0 {
            conflict_blocks.push(entry.block);
            match live_check_reparse_or_recall(&child_path) {
                Ok((lattrs, ltag, lis_dir, lsz, lmtime, lctime, lino)) => {
                    if lino != entry.reference {
                        skipped += 1;
                        *skipped_by_block.entry(entry.block).or_insert(0) += 1;
                        prog_skipped.fetch_add(1, Ordering::Relaxed);
                        if issues.len() < MAX_ISSUES {
                            issues.push(IssueRow {
                                path: child_path,
                                reason: config.strings.changed_since_scan.clone(),
                                block: entry.block,
                            });
                        }
                        continue;
                    }
                    e_attrs = lattrs;
                    e_tag = ltag;
                    e_is_dir = lis_dir;
                    e_size = lsz;
                    e_mtime = lmtime;
                    e_ctime = lctime;
                }
                Err(e) => {
                    skipped += 1;
                    *skipped_by_block.entry(entry.block).or_insert(0) += 1;
                    prog_skipped.fetch_add(1, Ordering::Relaxed);
                    if issues.len() < MAX_ISSUES {
                        issues.push(IssueRow {
                            path: child_path,
                            reason: e.to_string(),
                            block: entry.block,
                        });
                    }
                    continue;
                }
            }
        }

        if is_unsafe_attrs(e_attrs, e_tag) {
            skipped += 1;
            *skipped_by_block.entry(entry.block).or_insert(0) += 1;
            prog_skipped.fetch_add(1, Ordering::Relaxed);
            if issues.len() < MAX_ISSUES {
                issues.push(IssueRow {
                    path: child_path.clone(),
                    reason: format_link_reason(&child_path, e_attrs, e_is_dir, &config.strings),
                    block: entry.block,
                });
            }
            if e_is_dir {
                dir_entries.push(CachedDirEntry {
                    reference: entry.reference,
                    parent_ref,
                    path: String::new(),
                    parent_path: None,
                    name: entry.name.clone(),
                    flags_unsafe: true,
                    mtime_ns: e_mtime,
                    direct_size: 0,
                    direct_count: 0,
                    excluded_or_managed: false,
                });
            }
            continue;
        }

        if e_is_dir {
            let child_norm = normal_win_path(&child_path);
            let child_roots = classifier.inherit_roots(&stack[last_i].info.roots, &child_norm);
            orig_parts.push(entry.name.clone());
            lower_parts.push(lower_name);
            let child_info =
                classifier.build_folder_info_with_roots(child_roots, &orig_parts, &lower_parts);
            let child_depth = stack[last_i].depth + 1;
            let child_dl = is_downloads_folder(&child_info);
            let child_idx = folders.len() as u32;
            folders.push(FolderNode {
                path: child_path.clone(),
                parent: Some(stack[last_i].path.clone()),
                size: 0,
                count: 0,
                depth: child_depth,
                is_downloads: child_dl,
            });
            subtree_totals.push((0, 0, Some(parent_folder_idx)));

            let mut single_children = Vec::new();
            collect_dir_children(
                entry.reference,
                arena,
                &mut idx_scratch,
                &mut skip_flags,
                &mut name_map,
                &mut dir_children,
            );
            for ch in dir_children.drain(..) {
                match ch {
                    DirChild::Conflict { name, refs, blocks } => {
                        let cp = join_win(&child_path, name);
                        emit_conflict_issue(
                            &child_path,
                            &cp,
                            entry.reference,
                            &refs,
                            &blocks,
                            root,
                            name,
                            config,
                            emitter,
                            &mut issues,
                            &mut skipped,
                            &mut skipped_by_block,
                            &mut conflict_blocks,
                        );
                        prog_skipped.fetch_add(1, Ordering::Relaxed);
                    }
                    DirChild::Single(cidx) => single_children.push(cidx),
                }
            }
            stack.push(Frame {
                folder_idx: child_idx,
                path: child_path,
                reference: entry.reference,
                parent_ref,
                name: entry.name.clone(),
                mtime: e_mtime,
                depth: child_depth,
                info: child_info,
                direct_size: 0,
                direct_count: 0,
                child_items: single_children,
                cursor: 0,
            });
        } else {
            let ext = split_ext(&lower_name);
            let (kind, what, advice, reason, _) = classifier.judge(
                &entry.name,
                &lower_name,
                ext,
                e_size,
                e_mtime,
                &stack[last_i].info,
            );
            let (is_age, is_old_tmp, is_dl) =
                age_sensitive_flag(classifier, &stack[last_i].info, &lower_name, ext);
            if is_age {
                age_sensitive.push(AgeSensitiveEntry {
                    path: child_path,
                    block: entry.block,
                    is_old_tmp,
                    is_downloads: is_dl,
                    mtime_ns: e_mtime,
                });
            }
            let what_id = pool.intern_str(what.as_ref());
            let reason_id = pool.intern_str(reason.as_ref());
            files.push(FileRow {
                folder_idx: parent_folder_idx,
                name: entry.name.clone().into_boxed_str(),
                ext: ext.to_string().into_boxed_str(),
                kind,
                advice,
                what_id,
                reason_id,
                size: e_size,
                mtime: e_mtime,
                ctime: e_ctime,
                block: entry.block,
            });
            stack[last_i].direct_size += e_size;
            stack[last_i].direct_count += 1;
            batch_files += 1;
            batch_bytes += e_size;
            if batch_files >= 4096 {
                let tf = prog_files.fetch_add(batch_files, Ordering::Relaxed) + batch_files;
                let tb = prog_bytes.fetch_add(batch_bytes, Ordering::Relaxed) + batch_bytes;
                batch_files = 0;
                batch_bytes = 0;
                if let Ok(mut guard) = last_prog.try_lock() {
                    let now = Instant::now();
                    if now.duration_since(*guard) >= Duration::from_millis(200) {
                        *guard = now;
                        let ts = prog_skipped.load(Ordering::Relaxed);
                        emitter.progress(tf, tb, ts, &stack[last_i].path);
                    }
                }
            }
        }
    }
    if batch_files > 0 {
        prog_files.fetch_add(batch_files, Ordering::Relaxed);
        prog_bytes.fetch_add(batch_bytes, Ordering::Relaxed);
    }

    let root_size = folders[0].size;
    let root_count = folders[0].count;
    Ok(SubtreeOutput {
        parent_folder_idx: seed.parent_folder_idx,
        root_size,
        root_count,
        folders,
        files,
        pool,
        issues,
        skipped,
        skipped_by_block,
        conflict_blocks,
        age_sensitive,
        dir_entries,
    })
}

pub fn build_full_mft_inventory(
    root: &str,
    parsed: ParsedVolumeData,
    classifier: &Classifier,
    exclusions: &HashSet<String>,
    excluded_names: &HashSet<String>,
    config: &ScanConfig,
    cancel: &AtomicBool,
    emitter: &Emitter,
    out_folders: &mut Vec<FolderNode>,
    out_files: &mut Vec<FileRow>,
    out_pool: &mut StringPool,
    out_issues: &mut Vec<IssueRow>,
    skipped_counter: &mut i64,
) -> Result<(i64, i64, MftCacheData), MftError> {
    let est_entries = parsed
        .block_digests
        .len()
        .saturating_mul(RECORDS_PER_BLOCK * 5 / 8)
        .max(256);
    let mut arena_entries: Vec<ChildEntry> = Vec::with_capacity(est_entries);
    let mut next_sibling: Vec<u32> = Vec::with_capacity(est_entries);
    let mut first_child: HashMap<u64, u32> = HashMap::with_capacity(est_entries / 4);

    let mut split: HashMap<u64, ParsedRecord> = HashMap::new();
    let mut extensions: HashMap<u64, Vec<ParsedRecord>> = HashMap::new();
    let mut split_refs_set: HashSet<(u64, i32)> = HashSet::new();
    let mut conflict_blocks_set: HashSet<i32> = HashSet::new();
    let mut skipped_by_block_map: HashMap<i32, i64> = HashMap::new();
    let mut root_ref: Option<u64> = None;

    emitter.phase("merge");

    let mut add_record = |rec: ParsedRecord| -> Result<(), MftError> {
        if rec.names.is_empty() {
            return Ok(());
        }
        let mut links: Vec<(u64, String, bool)> = Vec::new();
        if rec.names.len() == 1 {
            let n = &rec.names[0];
            links.push((n.parent_ref, n.name.clone(), n.invalid_utf16));
        } else {
            let has_non_dos = rec.names.iter().any(|n| n.ns != 2);
            let mut seen: HashSet<(u64, &str)> = HashSet::new();
            for n in &rec.names {
                if has_non_dos && n.ns == 2 {
                    continue;
                }
                if seen.insert((n.parent_ref, n.name.as_str())) {
                    links.push((n.parent_ref, n.name.clone(), n.invalid_utf16));
                }
            }
        }
        let (created, modified, mut attrs) = match rec.times {
            Some(t) => t,
            None => return Err(MftError::Unsupported(config.strings.ntfs_missing_times.clone())),
        };
        if rec.directory && links.len() != 1 {
            return Err(MftError::Unsupported(config.strings.ntfs_missing_times.clone()));
        }
        if rec.reparse {
            attrs |= REPARSE;
        }
        if rec.has_ea && (attrs & REPARSE) == 0 {
            attrs &= !0x40000;
        }
        let size = rec.size.unwrap_or(0);
        for (parent_ref, name, inv_utf16) in links {
            let p_idx = parent_ref & REF_MASK;
            if p_idx < 16 && p_idx != ROOT_RECORD {
                continue;
            }
            if !is_safe_filename(&name, inv_utf16) {
                return Err(MftError::Unsupported(config.strings.ntfs_unsafe_name.clone()));
            }
            let e_idx = arena_entries.len() as u32;
            arena_entries.push(ChildEntry {
                name,
                reference: rec.reference,
                is_dir: rec.directory,
                size,
                mtime: modified,
                ctime: created,
                attrs,
                reparse_tag: rec.tag,
                block: rec.block,
            });
            let prev_head = first_child.insert(parent_ref, e_idx).unwrap_or(NONE_IDX);
            next_sibling.push(prev_head);
        }
        Ok(())
    };

    for (_, recs) in parsed.parsed_blocks {
        if cancel.load(Ordering::Relaxed) {
            return Err(MftError::Cancelled);
        }
        for rec in recs {
            if (rec.reference & REF_MASK) == ROOT_RECORD {
                if !rec.directory || rec.base_ref != 0 {
                    return Err(MftError::Unsupported(config.strings.ntfs_no_root.clone()));
                }
                root_ref = Some(rec.reference);
            } else if rec.base_ref != 0 {
                if (rec.base_ref & REF_MASK) >= 16 {
                    let base_blk = block_of_ref(rec.base_ref) as i32;
                    if base_blk != rec.block {
                        split_refs_set.insert((rec.base_ref, rec.block));
                    }
                    extensions.entry(rec.base_ref).or_default().push(rec);
                }
            } else if rec.split {
                split.insert(rec.reference, rec);
            } else {
                add_record(rec)?;
            }
        }
    }

    let r_ref = match root_ref {
        Some(r) => r,
        None => return Err(MftError::Unsupported(config.strings.ntfs_incomplete.clone())),
    };

    for (ref_id, mut rec) in split {
        if cancel.load(Ordering::Relaxed) {
            return Err(MftError::Cancelled);
        }
        if let Some(extras) = extensions.remove(&ref_id) {
            for extra in extras {
                rec.names.extend(extra.names);
                if rec.size.is_none() {
                    rec.size = extra.size;
                }
                if rec.times.is_none() {
                    rec.times = extra.times;
                }
                rec.has_ea |= extra.has_ea;
                rec.reparse |= extra.reparse;
                if rec.tag == 0 {
                    rec.tag = extra.tag;
                }
            }
        }
        add_record(rec)?;
    }

    if !extensions.is_empty() {
        return Err(MftError::Unsupported(config.strings.ntfs_ext_mismatch.clone()));
    }

    emitter.stage(root, &config.strings.method_mft_fast, true);

    let arena = ArenaRef {
        entries: &arena_entries,
        next_sibling: &next_sibling,
        first_child: &first_child,
    };

    let mut dir_entries: Vec<CachedDirEntry> = Vec::with_capacity(first_child.len() + 16);
    let mut age_sensitive: Vec<AgeSensitiveEntry> = Vec::new();
    let mut conflict_blocks_vec: Vec<i32> = Vec::new();

    let r_idx = out_folders.len() as u32;
    let r_roots = classifier.roots_from_scratch(root);
    let r_orig: Vec<String> = split_win_parts(root).into_iter().map(str::to_string).collect();
    let r_lower: Vec<String> = r_orig.iter().skip(1).map(|s| fast_to_lowercase(s)).collect();
    let r_info = classifier.build_folder_info_with_roots(r_roots, &r_orig, &r_lower);
    out_folders.push(FolderNode {
        path: root.to_string(),
        parent: None,
        size: 0,
        count: 0,
        depth: 0,
        is_downloads: is_downloads_folder(&r_info),
    });

    let mut idx_scratch = Vec::new();
    let mut skip_flags = Vec::new();
    let mut name_map = HashMap::new();
    let mut dir_children = Vec::new();

    let mut d1_candidates: Vec<(u32, String, InheritedRoots)> = Vec::new();
    let mut root_direct_size = 0i64;
    let mut root_direct_count = 0i64;

    // Depth 0: process root C:\ direct files & conflicts, collect Depth 1 subdirs
    collect_dir_children(
        r_ref,
        &arena,
        &mut idx_scratch,
        &mut skip_flags,
        &mut name_map,
        &mut dir_children,
    );
    for ch in dir_children.drain(..) {
        match ch {
            DirChild::Conflict { name, refs, blocks } => {
                let cp = join_win(root, name);
                emit_conflict_issue(
                    root,
                    &cp,
                    r_ref,
                    &refs,
                    &blocks,
                    root,
                    name,
                    config,
                    emitter,
                    out_issues,
                    skipped_counter,
                    &mut skipped_by_block_map,
                    &mut conflict_blocks_vec,
                );
            }
            DirChild::Single(entry_idx) => {
                let entry = &arena.entries[entry_idx as usize];
                let lower_name = fast_to_lowercase(&entry.name);
                let child_path = join_win(root, &entry.name);
                if lower_name == "$recycle.bin" || lower_name == "system volume information" {
                    *skipped_counter += 1;
                    *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                    if out_issues.len() < MAX_ISSUES {
                        out_issues.push(IssueRow {
                            path: child_path.clone(),
                            reason: config.strings.win_managed.clone(),
                            block: entry.block,
                        });
                    }
                    if entry.is_dir {
                        dir_entries.push(CachedDirEntry {
                            reference: entry.reference,
                            parent_ref: r_ref,
                            path: String::new(),
                            parent_path: None,
                            name: entry.name.clone(),
                            flags_unsafe: is_unsafe_attrs(entry.attrs, entry.reparse_tag),
                            mtime_ns: entry.mtime,
                            direct_size: 0,
                            direct_count: 0,
                            excluded_or_managed: false,
                        });
                    }
                    continue;
                }
                if excluded_names.contains(&lower_name)
                    && exclusions.contains(&normal_win_path(&child_path))
                {
                    if entry.is_dir {
                        dir_entries.push(CachedDirEntry {
                            reference: entry.reference,
                            parent_ref: r_ref,
                            path: String::new(),
                            parent_path: None,
                            name: entry.name.clone(),
                            flags_unsafe: is_unsafe_attrs(entry.attrs, entry.reparse_tag),
                            mtime_ns: entry.mtime,
                            direct_size: 0,
                            direct_count: 0,
                            excluded_or_managed: false,
                        });
                    }
                    continue;
                }
                let mut e_attrs = entry.attrs;
                let mut e_tag = entry.reparse_tag;
                let mut e_is_dir = entry.is_dir;
                let mut e_size = entry.size;
                let mut e_mtime = entry.mtime;
                let mut e_ctime = entry.ctime;
                if (e_attrs & 0x40000) != 0 && (e_attrs & (0x1000 | 0x400000)) == 0 {
                    conflict_blocks_vec.push(entry.block);
                    match live_check_reparse_or_recall(&child_path) {
                        Ok((lattrs, ltag, lis_dir, lsz, lmtime, lctime, lino)) => {
                            if lino != entry.reference {
                                *skipped_counter += 1;
                                *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                                if out_issues.len() < MAX_ISSUES {
                                    out_issues.push(IssueRow {
                                        path: child_path,
                                        reason: config.strings.changed_since_scan.clone(),
                                        block: entry.block,
                                    });
                                }
                                continue;
                            }
                            e_attrs = lattrs;
                            e_tag = ltag;
                            e_is_dir = lis_dir;
                            e_size = lsz;
                            e_mtime = lmtime;
                            e_ctime = lctime;
                        }
                        Err(e) => {
                            *skipped_counter += 1;
                            *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                            if out_issues.len() < MAX_ISSUES {
                                out_issues.push(IssueRow {
                                    path: child_path,
                                    reason: e.to_string(),
                                    block: entry.block,
                                });
                            }
                            continue;
                        }
                    }
                }
                if is_unsafe_attrs(e_attrs, e_tag) {
                    *skipped_counter += 1;
                    *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                    if out_issues.len() < MAX_ISSUES {
                        out_issues.push(IssueRow {
                            path: child_path.clone(),
                            reason: format_link_reason(&child_path, e_attrs, e_is_dir, &config.strings),
                            block: entry.block,
                        });
                    }
                    if e_is_dir {
                        dir_entries.push(CachedDirEntry {
                            reference: entry.reference,
                            parent_ref: r_ref,
                            path: String::new(),
                            parent_path: None,
                            name: entry.name.clone(),
                            flags_unsafe: true,
                            mtime_ns: e_mtime,
                            direct_size: 0,
                            direct_count: 0,
                            excluded_or_managed: false,
                        });
                    }
                    continue;
                }
                if e_is_dir {
                    let child_norm = normal_win_path(&child_path);
                    let child_roots = classifier.inherit_roots(&r_info.roots, &child_norm);
                    d1_candidates.push((entry_idx, lower_name, child_roots));
                } else {
                    let ext = split_ext(&lower_name);
                    let (kind, what, advice, reason, _) =
                        classifier.judge(&entry.name, &lower_name, ext, e_size, e_mtime, &r_info);
                    let (is_age, is_old_tmp, is_dl) =
                        age_sensitive_flag(classifier, &r_info, &lower_name, ext);
                    if is_age {
                        age_sensitive.push(AgeSensitiveEntry {
                            path: child_path,
                            block: entry.block,
                            is_old_tmp,
                            is_downloads: is_dl,
                            mtime_ns: e_mtime,
                        });
                    }
                    let what_id = out_pool.intern_str(what.as_ref());
                    let reason_id = out_pool.intern_str(reason.as_ref());
                    out_files.push(FileRow {
                        folder_idx: r_idx,
                        name: entry.name.clone().into_boxed_str(),
                        ext: ext.to_string().into_boxed_str(),
                        kind,
                        advice,
                        what_id,
                        reason_id,
                        size: e_size,
                        mtime: e_mtime,
                        ctime: e_ctime,
                        block: entry.block,
                    });
                    root_direct_size += e_size;
                    root_direct_count += 1;
                }
            }
        }
    }
    dir_entries.push(CachedDirEntry {
        reference: r_ref,
        parent_ref: r_ref,
        path: String::new(),
        parent_path: None,
        name: String::new(),
        flags_unsafe: false,
        mtime_ns: 0,
        direct_size: root_direct_size,
        direct_count: root_direct_count,
        excluded_or_managed: false,
    });

    // Depth 1: expand each depth-1 directory's direct files and seed Depth 2 subtrees for rayon
    let mut d1_indices: Vec<u32> = Vec::with_capacity(d1_candidates.len());
    let mut work_seeds: Vec<SubtreeSeed> = Vec::with_capacity(256);

    for (d1_entry_idx, d1_lower, d1_roots) in d1_candidates {
        if cancel.load(Ordering::Relaxed) {
            return Err(MftError::Cancelled);
        }
        let d1_entry = &arena.entries[d1_entry_idx as usize];
        let d1_path = join_win(root, &d1_entry.name);
        let mut d1_orig = r_orig.clone();
        d1_orig.push(d1_entry.name.clone());
        let mut d1_lower_parts = r_lower.clone();
        d1_lower_parts.push(d1_lower);
        let d1_info =
            classifier.build_folder_info_with_roots(d1_roots.clone(), &d1_orig, &d1_lower_parts);
        let d1_dl = is_downloads_folder(&d1_info);
        let d1_folder_idx = out_folders.len() as u32;
        out_folders.push(FolderNode {
            path: d1_path.clone(),
            parent: Some(root.to_string()),
            size: 0,
            count: 0,
            depth: 1,
            is_downloads: d1_dl,
        });
        d1_indices.push(d1_folder_idx);

        let mut d1_direct_size = 0i64;
        let mut d1_direct_count = 0i64;

        collect_dir_children(
            d1_entry.reference,
            &arena,
            &mut idx_scratch,
            &mut skip_flags,
            &mut name_map,
            &mut dir_children,
        );
        for ch in dir_children.drain(..) {
            match ch {
                DirChild::Conflict { name, refs, blocks } => {
                    let cp = join_win(&d1_path, name);
                    emit_conflict_issue(
                        &d1_path,
                        &cp,
                        d1_entry.reference,
                        &refs,
                        &blocks,
                        root,
                        name,
                        config,
                        emitter,
                        out_issues,
                        skipped_counter,
                        &mut skipped_by_block_map,
                        &mut conflict_blocks_vec,
                    );
                }
                DirChild::Single(entry_idx) => {
                    let entry = &arena.entries[entry_idx as usize];
                    let lower_name = fast_to_lowercase(&entry.name);
                    let child_path = join_win(&d1_path, &entry.name);
                    if lower_name == "$recycle.bin" || lower_name == "system volume information" {
                        *skipped_counter += 1;
                        *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                        if out_issues.len() < MAX_ISSUES {
                            out_issues.push(IssueRow {
                                path: child_path.clone(),
                                reason: config.strings.win_managed.clone(),
                                block: entry.block,
                            });
                        }
                        if entry.is_dir {
                            dir_entries.push(CachedDirEntry {
                                reference: entry.reference,
                                parent_ref: d1_entry.reference,
                                path: String::new(),
                                parent_path: None,
                                name: entry.name.clone(),
                                flags_unsafe: is_unsafe_attrs(entry.attrs, entry.reparse_tag),
                                mtime_ns: entry.mtime,
                                direct_size: 0,
                                direct_count: 0,
                                excluded_or_managed: false,
                            });
                        }
                        continue;
                    }
                    if excluded_names.contains(&lower_name)
                        && exclusions.contains(&normal_win_path(&child_path))
                    {
                        if entry.is_dir {
                            dir_entries.push(CachedDirEntry {
                                reference: entry.reference,
                                parent_ref: d1_entry.reference,
                                path: String::new(),
                                parent_path: None,
                                name: entry.name.clone(),
                                flags_unsafe: is_unsafe_attrs(entry.attrs, entry.reparse_tag),
                                mtime_ns: entry.mtime,
                                direct_size: 0,
                                direct_count: 0,
                                excluded_or_managed: false,
                            });
                        }
                        continue;
                    }
                    let mut e_attrs = entry.attrs;
                    let mut e_tag = entry.reparse_tag;
                    let mut e_is_dir = entry.is_dir;
                    let mut e_size = entry.size;
                    let mut e_mtime = entry.mtime;
                    let mut e_ctime = entry.ctime;
                    if (e_attrs & 0x40000) != 0 && (e_attrs & (0x1000 | 0x400000)) == 0 {
                        conflict_blocks_vec.push(entry.block);
                        match live_check_reparse_or_recall(&child_path) {
                            Ok((lattrs, ltag, lis_dir, lsz, lmtime, lctime, lino)) => {
                                if lino != entry.reference {
                                    *skipped_counter += 1;
                                    *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                                    if out_issues.len() < MAX_ISSUES {
                                        out_issues.push(IssueRow {
                                            path: child_path,
                                            reason: config.strings.changed_since_scan.clone(),
                                            block: entry.block,
                                        });
                                    }
                                    continue;
                                }
                                e_attrs = lattrs;
                                e_tag = ltag;
                                e_is_dir = lis_dir;
                                e_size = lsz;
                                e_mtime = lmtime;
                                e_ctime = lctime;
                            }
                            Err(e) => {
                                *skipped_counter += 1;
                                *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                                if out_issues.len() < MAX_ISSUES {
                                    out_issues.push(IssueRow {
                                        path: child_path,
                                        reason: e.to_string(),
                                        block: entry.block,
                                    });
                                }
                                continue;
                            }
                        }
                    }
                    if is_unsafe_attrs(e_attrs, e_tag) {
                        *skipped_counter += 1;
                        *skipped_by_block_map.entry(entry.block).or_insert(0) += 1;
                        if out_issues.len() < MAX_ISSUES {
                            out_issues.push(IssueRow {
                                path: child_path.clone(),
                                reason: format_link_reason(
                                    &child_path,
                                    e_attrs,
                                    e_is_dir,
                                    &config.strings,
                                ),
                                block: entry.block,
                            });
                        }
                        if e_is_dir {
                            dir_entries.push(CachedDirEntry {
                                reference: entry.reference,
                                parent_ref: d1_entry.reference,
                                path: String::new(),
                                parent_path: None,
                                name: entry.name.clone(),
                                flags_unsafe: true,
                                mtime_ns: e_mtime,
                                direct_size: 0,
                                direct_count: 0,
                                excluded_or_managed: false,
                            });
                        }
                        continue;
                    }
                    if e_is_dir {
                        let child_norm = normal_win_path(&child_path);
                        let child_roots = classifier.inherit_roots(&d1_roots, &child_norm);
                        work_seeds.push(SubtreeSeed {
                            parent_folder_idx: d1_folder_idx,
                            parent_path: d1_path.clone(),
                            parent_ref: d1_entry.reference,
                            entry_idx,
                            roots: child_roots,
                            orig_parts: d1_orig.clone(),
                            lower_parts: d1_lower_parts.clone(),
                            depth: 2,
                            is_downloads: d1_dl,
                        });
                    } else {
                        let ext = split_ext(&lower_name);
                        let (kind, what, advice, reason, _) = classifier.judge(
                            &entry.name,
                            &lower_name,
                            ext,
                            e_size,
                            e_mtime,
                            &d1_info,
                        );
                        let (is_age, is_old_tmp, is_dl) =
                            age_sensitive_flag(classifier, &d1_info, &lower_name, ext);
                        if is_age {
                            age_sensitive.push(AgeSensitiveEntry {
                                path: child_path,
                                block: entry.block,
                                is_old_tmp,
                                is_downloads: is_dl,
                                mtime_ns: e_mtime,
                            });
                        }
                        let what_id = out_pool.intern_str(what.as_ref());
                        let reason_id = out_pool.intern_str(reason.as_ref());
                        out_files.push(FileRow {
                            folder_idx: d1_folder_idx,
                            name: entry.name.clone().into_boxed_str(),
                            ext: ext.to_string().into_boxed_str(),
                            kind,
                            advice,
                            what_id,
                            reason_id,
                            size: e_size,
                            mtime: e_mtime,
                            ctime: e_ctime,
                            block: entry.block,
                        });
                        d1_direct_size += e_size;
                        d1_direct_count += 1;
                    }
                }
            }
        }
        out_folders[d1_folder_idx as usize].size = d1_direct_size;
        out_folders[d1_folder_idx as usize].count = d1_direct_count;
        dir_entries.push(CachedDirEntry {
            reference: d1_entry.reference,
            parent_ref: r_ref,
            path: String::new(),
            parent_path: None,
            name: d1_entry.name.clone(),
            flags_unsafe: false,
            mtime_ns: d1_entry.mtime,
            direct_size: d1_direct_size,
            direct_count: d1_direct_count,
            excluded_or_managed: false,
        });
    }

    // Traverse all depth-2 subtrees in parallel across CPU cores!
    let prog_files = AtomicI64::new(root_direct_count);
    let prog_bytes = AtomicI64::new(root_direct_size);
    let prog_skipped = AtomicI64::new(*skipped_counter);
    let last_prog = Mutex::new(Instant::now() - Duration::from_secs(1));

    let results: Result<Vec<SubtreeOutput>, MftError> = work_seeds
        .into_par_iter()
        .map(|seed| {
            process_subtree(
                seed,
                root,
                &arena,
                classifier,
                exclusions,
                excluded_names,
                config,
                cancel,
                emitter,
                &prog_files,
                &prog_bytes,
                &prog_skipped,
                &last_prog,
            )
        })
        .collect();
    let subtree_outputs = results?;

    // Merge worker results cleanly into root outputs
    for sub in subtree_outputs {
        let f_base = out_folders.len() as u32;
        out_folders[sub.parent_folder_idx as usize].size += sub.root_size;
        out_folders[sub.parent_folder_idx as usize].count += sub.root_count;
        out_folders.extend(sub.folders);

        let remap: Vec<u32> = sub
            .pool
            .as_slice()
            .iter()
            .map(|s| out_pool.intern_str(s))
            .collect();
        out_files.reserve(sub.files.len());
        for mut f in sub.files {
            f.folder_idx += f_base;
            f.what_id = remap[f.what_id as usize];
            f.reason_id = remap[f.reason_id as usize];
            out_files.push(f);
        }

        *skipped_counter += sub.skipped;
        for (blk, cnt) in sub.skipped_by_block {
            *skipped_by_block_map.entry(blk).or_insert(0) += cnt;
        }
        for iss in sub.issues {
            if out_issues.len() < MAX_ISSUES {
                out_issues.push(iss);
            }
        }
        conflict_blocks_vec.extend(sub.conflict_blocks);
        age_sensitive.extend(sub.age_sensitive);
        dir_entries.extend(sub.dir_entries);
    }

    // Final rollup of depth-1 directories into root (r_idx)
    let mut r_total_size = root_direct_size;
    let mut r_total_count = root_direct_count;
    for d1_idx in d1_indices {
        r_total_size += out_folders[d1_idx as usize].size;
        r_total_count += out_folders[d1_idx as usize].count;
    }
    out_folders[r_idx as usize].size = r_total_size;
    out_folders[r_idx as usize].count = r_total_count;

    conflict_blocks_set.extend(conflict_blocks_vec);
    let mut split_refs: Vec<(u64, i32)> = split_refs_set.into_iter().collect();
    split_refs.sort_unstable();
    let mut conflict_blocks: Vec<i32> = conflict_blocks_set.into_iter().collect();
    conflict_blocks.sort_unstable();
    let mut skipped_by_block: Vec<(i32, i64)> = skipped_by_block_map.into_iter().collect();
    skipped_by_block.sort_unstable_by_key(|p| p.0);

    let cache_data = MftCacheData {
        volume_serial: parsed.serial,
        sector_size: parsed.sector,
        record_size: parsed.record_size,
        mft_start_lcn: parsed.start_lcn,
        mft_length: parsed.length,
        block_digests: parsed.block_digests,
        mft_read_end_ns: parsed.read_end_ns,
        dir_entries,
        split_refs,
        conflict_blocks,
        age_sensitive,
        skipped_by_block,
    };

    Ok((r_total_count, r_total_size, cache_data))
}

fn resolve_conflict_outcome(
    parent_path: &str,
    child_path: &str,
    parent_ref: u64,
    refs: &[u64],
) -> (&'static str, Option<u64>) {
    match live_check_reparse_or_recall(parent_path) {
        Ok((attrs, tag, _, _, _, _, ino)) => {
            if is_unsafe_attrs(attrs, tag) || ino != parent_ref {
                return ("parent_changed", None);
            }
        }
        Err(_) => return ("unavailable", None),
    }
    match live_check_reparse_or_recall(child_path) {
        Ok((_, _, _, _, _, _, ino)) => {
            if refs.contains(&ino) {
                ("matched", Some(ino))
            } else {
                ("replaced", Some(ino))
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => ("missing", None),
        Err(_) => ("unavailable", None),
    }
}
