<?php
// Operator-only dispatch window; never changes account preferences or scientific rows.
// shared_8b opens Intel/NVIDIA Vulkan classes over the same audited, bounded workunit range.
// Xiaomi-OCR-0 (0.8B) classes (#1776): shipped closed, opened one audited workunit at a time like
// the other independent classes and never generally. The four GPU classes take batch 108 and the
// CPU class, mt_x08, batch 110, so no workunit is read by both kinds. `--plan-class x08` (#1867)
// opens the GPU classes together over the workunits of named Xiaomi-OCR-0 roots, and
// `--plan-class x08-cpu` opens mt_x08 alone the same way: the #968
// benchmark roots at once, the production roots only with --production, which stays off until
// the benchmark replicate is scored. Any other study's root (`*-x08`) needs --study: its readings
// are for a comparison only. Any other workunit of that batch inside the range refuses it.
const NATIVE_XIAOMI_CLASSES = ["mt_x08", "apple_gpu_x08", "nvidia_vulkan_x08", "intel_vulkan_x08", "amd_vulkan_x08"];
const X08_GROUPS = [
    "x08" => ["batch" => 108, "classes" => ["apple_gpu_x08", "nvidia_vulkan_x08", "intel_vulkan_x08", "amd_vulkan_x08"]],
    "x08-cpu" => ["batch" => 110, "classes" => ["mt_x08"]],
];
const X08_BENCHMARK_ROOT = '/^bench-968-x08-[a-z0-9][a-z0-9-]{0,30}$/D';
const X08_PRODUCTION_ROOT = '/^x08-[a-z0-9][a-z0-9-]{0,36}$/D';
const X08_STUDY_ROOT = '/^(?!bench-|x08-)[a-z0-9][a-z0-9-]{0,40}-x08$/D';
const X08_DISK_BOUND = 12884901888;
const NATIVE_QWEN_CLASSES = ["nvidia_cuda_2b", "nvidia_cuda_8b", "intel_vulkan_8b", "nvidia_vulkan_8b", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b", "amd_vulkan_8b", ...NATIVE_XIAOMI_CLASSES];
// Classes with a window of their own: opening or stopping another class leaves them alone.
const INDEPENDENT_QWEN_CLASSES = ["nvidia_cuda_8b", "amd_vulkan_8b", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b", ...NATIVE_XIAOMI_CLASSES];
// Native classes that run the 2B model on batch-2 workunits; the rest run 8B on batch 8.
const NATIVE_QWEN_2B_CLASSES = ["nvidia_cuda_2b", "nvidia_vulkan_2b"];
const SHARED_QWEN_CLASSES = ["intel_vulkan_8b", "nvidia_vulkan_8b"];
const TIEBREAKER_QWEN_CLASSES = ["intel_vulkan_8b", "nvidia_vulkan_8b", "shared_8b"];
// A contiguous range of up to ten workunits: the shared window, or Intel's alone, which the
// refill opens while nvidia_vulkan_8b is generally admitted (#1445), or CUDA 8B's for its
// first volunteer units (#2314).
const RANGE_QWEN_CLASSES = ["shared_8b", "intel_vulkan_8b", "nvidia_cuda_8b"];
// Classes whose window can name a workunit staged for chosen hosts (create_work
// --no_new_results, then assignment rows): it has no results until the scheduler makes them.
// AMD's default window takes nothing else; CUDA 8B's also takes an ordinary unsent pair.
const TARGETED_QWEN_CLASSES = ["amd_vulkan_8b", "nvidia_cuda_8b"];
const AMD_GENERAL_MARKER = "usnm-amd-general-admission-v1";
// General admission: the class takes any of the app's work, with no workunit bounds. The
// marker records the operator's choice, so a plan-policy refresh keeps it (refresh-plan-policy.py).
// nvidia_vulkan_8b qualified on usnm-rtx-compute's 17 audited units (13 valid, none failed).
// intel_vulkan_8b follows NVIDIA only: the refill owns Intel's window until then, and a fresh-pair
// window found none to open after 4 November while Intel's last 104 replicas were 102 valid.
const NVIDIA_GENERAL_MARKER = "usnm-nvidia-general-admission-v1";
const INTEL_GENERAL_MARKER = "usnm-intel-general-admission-v1";
// nvidia_vulkan_6gb_8b (partial offload for 6 GB NVIDIA cards) is independent like AMD. Its
// max_gpu_ram_mb keeps it off cards nvidia_vulkan_8b admits, which needs the patched scheduler
// (boinc/scripts/patch-server-gpu-ram-cap.py): stock BOINC skips the tag and caps nothing.
const NVIDIA_6GB_GENERAL_MARKER = "usnm-nvidia-6gb-general-admission-v1";
// nvidia_cuda_8b (#2314) is independent too: it can open and close while Vulkan stays open, and
// the scheduler picks between the two versions on a card both admit.
const NVIDIA_CUDA_GENERAL_MARKER = "usnm-nvidia-cuda-general-admission-v1";
const GENERAL_MARKERS = [
    "amd_vulkan_8b" => AMD_GENERAL_MARKER,
    "nvidia_vulkan_8b" => NVIDIA_GENERAL_MARKER,
    "intel_vulkan_8b" => INTEL_GENERAL_MARKER,
    "nvidia_vulkan_6gb_8b" => NVIDIA_6GB_GENERAL_MARKER,
    "nvidia_cuda_8b" => NVIDIA_CUDA_GENERAL_MARKER,
];

const NVIDIA_6GB_MAX_GPU_RAM_MB = "6999";

// A window change can leave unsent results that no class takes any more: seven batch-108 workunits
// sat below a moved x08 window for weeks. Every change reports them (stranded_unsent_workunits)
// and journals them; an opening's --apply refuses them without --accept-stranded. Two scopes only
// report: qwen-auto-cohort.py moves their window on a timer, leaves unsent replicas behind by
// design and counts them itself, so a refusal would stop it. --stop never refuses.
const STRANDED_REPORT_ONLY = ["shared_8b", "intel_vulkan_8b"];
const STRANDED_IDS = 20;
// The read is in a process of its own with this limit, so a database that is down, slow or ends
// PHP can't hold up a stop or a controller tick. A tick has 20 seconds for everything and runs this
// helper twice, so in the two report-only scopes --apply skips the read (status not_read) and the
// preview has the numbers. An opening that may refuse waits longer, since it needs the answer.
const STRANDED_READ_SECONDS = 3;
const STRANDED_GATE_SECONDS = 15;
// That long read is made before the policy lock, so it holds up no stop or controller tick. Under
// the lock, and under the table locks where the change takes them, an opening reads only the live
// versions and the results made since, with this limit.
const STRANDED_RECHECK_SECONDS = 2;
const STRANDED_UNIT_LIMIT = 100000;

// Before the 6 GB class opens generally, the live scheduler binary must parse max_gpu_ram_mb
// and the policy being edited must carry the reviewed ceiling: at startup the patched binary
// can be in place before the policy is refreshed, and without the ceiling every 7 GB card
// would be eligible for the partial-offload version.
function native_qwen_gpu_ram_cap_guard($project, $xml) {
    $cgi = "$project/cgi-bin/cgi";
    $binary = is_file($cgi) && !is_link($cgi) ? file_get_contents($cgi) : false;
    if ($binary === false || strpos($binary, "max_gpu_ram_mb") === false) {
        throw new RuntimeException("The scheduler at $cgi does not support max_gpu_ram_mb: deploy the patched base image first");
    }
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $caps = (new DOMXPath($doc))->query("//plan_class[name='nvidia_vulkan_6gb_8b']/max_gpu_ram_mb");
    if ($caps->length !== 1 || trim($caps->item(0)->textContent) !== NVIDIA_6GB_MAX_GPU_RAM_MB) {
        throw new RuntimeException("nvidia_vulkan_6gb_8b needs exactly one max_gpu_ram_mb of "
            . NVIDIA_6GB_MAX_GPU_RAM_MB . " in the live policy: refresh the plan policy first");
    }
}

function native_qwen_general_xml($xml, $plan_class = "amd_vulkan_8b") {
    if (!isset(GENERAL_MARKERS[$plan_class])) throw new RuntimeException("No general admission for $plan_class");
    $marker = GENERAL_MARKERS[$plan_class];
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $xpath = new DOMXPath($doc);
    $nodes = $xpath->query("//plan_class[name='$plan_class']");
    if ($nodes->length !== 1) throw new RuntimeException("Missing or duplicate $plan_class class");
    $node = $nodes->item(0);
    if ($xpath->query("project_prefs_tag", $node)->length) throw new RuntimeException("Unexpected $plan_class account gate");
    $markers = $xpath->query("comment()[normalize-space(.)='$marker']", $node);
    $low = $xpath->query("min_wu_id", $node);
    $high = $xpath->query("max_wu_id", $node);
    if ($plan_class === "intel_vulkan_8b"
        && !in_array("nvidia_vulkan_8b", native_qwen_general_admitted($xml), true)) {
        throw new RuntimeException("Intel general admission needs NVIDIA general admission first");
    }
    if ($markers->length === 1 && $low->length === 0 && $high->length === 0) return $xml;
    if ($markers->length !== 0 || $low->length !== 1 || $high->length !== 1
        || !preg_match('/^[1-9][0-9]*$/D', $low->item(0)->nodeValue)
        || !preg_match('/^[1-9][0-9]*$/D', $high->item(0)->nodeValue)
        || !(($low->item(0)->nodeValue === "2" && $high->item(0)->nodeValue === "1")
            || (intval($low->item(0)->nodeValue) > 1 && (in_array($plan_class, INDEPENDENT_QWEN_CLASSES, true)
                && !in_array($plan_class, RANGE_QWEN_CLASSES, true)
                // AMD's and 6 GB's windows are one workunit; the others' can be a range (up to ten).
                ? $low->item(0)->nodeValue === $high->item(0)->nodeValue
                : intval($high->item(0)->nodeValue) >= intval($low->item(0)->nodeValue)
                    && intval($high->item(0)->nodeValue) - intval($low->item(0)->nodeValue) < 10)))) {
        throw new RuntimeException("Invalid $plan_class admission state");
    }
    $node->removeChild($low->item(0));
    $node->removeChild($high->item(0));
    $node->appendChild($doc->createComment($marker));
    return $doc->saveXML();
}

// The classes in GENERAL_MARKERS that a policy admits generally: the marker and no bounds.
function native_qwen_general_admitted($xml) {
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $xpath = new DOMXPath($doc);
    $open = [];
    foreach (GENERAL_MARKERS as $name => $marker) {
        foreach ($xpath->query("//plan_class[name='$name']") as $node) {
            if ($xpath->query("comment()[normalize-space(.)='$marker']", $node)->length === 1
                && $xpath->query("min_wu_id|max_wu_id", $node)->length === 0) $open[] = $name;
        }
    }
    return $open;
}

// The classes the journal means to be generally admitted after a change from $original to
// $updated (#1715), and the newest earlier record's modification time. A record's
// general_admission is only the policy that change left, so a closure nothing journalled (a
// refresh from an older image) dropped out of it at the next unrelated window. The intent
// starts from the newest earlier record's general_intent (its general_admission before the
// field existed), loses a class only when this change itself closes that class's general
// admission, and gains every class this change leaves admitted. An earlier record that can't
// be read counts as no intent: a damaged journal must not block a stop.
//
// Modification times are whole seconds here, and the collector orders by nanoseconds. Records
// this function has seen written never share a second (native_qwen_cohort_write), but older
// ones can. Among records that share the newest second, the last is the one whose
// after_sha256 no other of them starts from; when that names no single record, the intent is
// every class any of them lists, which can report a closure that was journalled and can't
// hide one that wasn't.
function native_qwen_general_intent($journal, $original, $updated) {
    $newest = null;
    $tied = [];
    $names = is_dir($journal) ? scandir($journal) : [];
    if ($names === false) throw new RuntimeException("Cannot list journal");
    foreach ($names as $name) {
        $file = "$journal/$name";
        if (substr($name, -5) !== ".json" || is_link($file) || !is_file($file)) continue;
        $time = filemtime($file);
        if ($time === false) throw new RuntimeException("Cannot read journal");
        if ($newest === null || $time > $newest) {
            $newest = $time;
            $tied = [];
        }
        if ($time === $newest) $tied[] = $name;
    }
    $records = [];
    foreach ($tied as $name) {
        $text = file_get_contents("$journal/$name");
        $record = $text === false ? null : json_decode($text, true);
        $records[] = is_array($record) ? $record : [];
    }
    $starts = array_column($records, "before_sha256");
    $last = array_values(array_filter($records, function($record) use ($starts) {
        return isset($record["after_sha256"]) && !in_array($record["after_sha256"], $starts, true);
    }));
    $intent = [];
    foreach (count($last) === 1 ? $last : $records as $record) {
        $earlier = $record["general_intent"] ?? $record["general_admission"] ?? [];
        foreach (is_array($earlier) ? $earlier : [] as $name) {
            if (is_string($name) && isset(GENERAL_MARKERS[$name])) $intent[$name] = true;
        }
    }
    $after = native_qwen_general_admitted($updated);
    foreach (array_diff(native_qwen_general_admitted($original), $after) as $name) unset($intent[$name]);
    foreach ($after as $name) $intent[$name] = true;
    $intent = array_keys($intent);
    sort($intent);
    return [$intent, $newest];
}

// $keep_general (with --stop only) closes this scope's bounded windows as --stop does and
// leaves general admission; independent windows keep their own stops.
function native_qwen_cohort_xml($xml, $plan_class, $workunit_id, $last_id = null, $keep_general = false) {
    // Independent classes have windows of their own; shared refills leave them alone.
    $classes = in_array($plan_class, INDEPENDENT_QWEN_CLASSES, true) ? [$plan_class]
        : array_values(array_diff(NATIVE_QWEN_CLASSES, INDEPENDENT_QWEN_CLASSES));
    if ($plan_class === "shared_8b") $classes[] = "docker_nvidia_cuda_8b";
    $last_id = $last_id ?? $workunit_id;
    if ((!in_array($plan_class, $classes, true) && $plan_class !== "shared_8b")
        || $workunit_id < 0 || $workunit_id === 1 || $last_id < $workunit_id
        || $last_id - $workunit_id >= 10
        || (!in_array($plan_class, RANGE_QWEN_CLASSES, true) && $last_id !== $workunit_id)
        || ($keep_general && $workunit_id !== 0)) {
        throw new RuntimeException("Unsupported native cohort");
    }
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $xpath = new DOMXPath($doc);
    foreach ($classes as $name) {
        $nodes = $xpath->query("//plan_class[name='$name']");
        if ($nodes->length !== 1) throw new RuntimeException("Missing or duplicate native class");
        $node = $nodes->item(0);
        if ($xpath->query("project_prefs_tag", $node)->length) {
            throw new RuntimeException("Deploy project-participation policy first");
        }
        $open_here = $workunit_id > 1 && ($name === $plan_class
            || ($plan_class === "shared_8b" && in_array($name, SHARED_QWEN_CLASSES, true)));
        if (isset(GENERAL_MARKERS[$name])) {
            $markers = $xpath->query("comment()[normalize-space(.)='".GENERAL_MARKERS[$name]."']", $node);
            if ($markers->length) {
                if ($markers->length !== 1 || $xpath->query("min_wu_id|max_wu_id", $node)->length) {
                    throw new RuntimeException("Invalid explicit $name general admission");
                }
                // A window for another class leaves this one generally admitted, as does
                // --stop --keep-general; --stop, or a window for this class itself, replaces
                // general admission with bounds. Independent classes are only in their own scope.
                if (!in_array($name, INDEPENDENT_QWEN_CLASSES, true) && (($workunit_id > 1 && !$open_here) || $keep_general)) continue;
                $node->removeChild($markers->item(0));
                $node->appendChild($doc->createElement("min_wu_id"));
                $node->appendChild($doc->createElement("max_wu_id"));
            }
        }
        foreach (["min_wu_id", "max_wu_id"] as $tag) {
            $fields = $xpath->query($tag, $node);
            if ($fields->length === 0 && $name === "docker_nvidia_cuda_8b") {
                $node->appendChild($doc->createElement($tag));
                $fields = $xpath->query($tag, $node);
            }
            if ($fields->length !== 1) throw new RuntimeException("Missing bounded cohort field");
            $fields->item(0)->nodeValue = $open_here
                ? ($tag === "min_wu_id" ? $workunit_id : $last_id)
                : ($tag === "min_wu_id" ? 2 : 1);
        }
    }
    $out = $doc->saveXML();
    // Intel's general admission rides on NVIDIA's: a window that ends NVIDIA's alone would leave
    // a policy every later tick rejects, so it must close or narrow Intel's too (#1645).
    $admitted = native_qwen_general_admitted($out);
    if (in_array("intel_vulkan_8b", $admitted, true) && !in_array("nvidia_vulkan_8b", $admitted, true)) {
        throw new RuntimeException("Intel general admission needs NVIDIA's: open a shared_8b window or --stop instead");
    }
    return $out;
}

// Whether every class in this operation's scope, other than the ones it opens, is closed
// (min_wu_id 2, max_wu_id 1) in the resulting policy. A preserved general admission is open.
// Independent windows have no other class to close.
function native_qwen_other_closed($xml, $plan_class) {
    if (in_array($plan_class, INDEPENDENT_QWEN_CLASSES, true)) return true;
    $scope = array_values(array_diff(NATIVE_QWEN_CLASSES, INDEPENDENT_QWEN_CLASSES));
    $opened = $plan_class === "shared_8b" ? SHARED_QWEN_CLASSES : [$plan_class];
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $xpath = new DOMXPath($doc);
    foreach (array_diff($scope, $opened) as $name) {
        $node = $xpath->query("//plan_class[name='$name']")->item(0);
        if (!$node || $xpath->query("min_wu_id", $node)->item(0)?->nodeValue !== "2"
            || $xpath->query("max_wu_id", $node)->item(0)?->nodeValue !== "1") return false;
    }
    return true;
}

// An AMD ordinary canary admits one ordinary (non-assignment) workunit to AMD exactly as the
// NVIDIA/Intel windows do: two unsent generic replicas, so its peer is that workunit's normal
// replica on any eligible host. The default AMD window still requires targeted staging.
// A tiebreaker admits Intel/NVIDIA to the one unsent replica the transitioner created after an
// inconclusive quorum. Earlier results stay untouched; the normal validator compares the new one,
// and <one_result_per_host_per_wu/> keeps it on a host other than the inconclusive ones.
function native_qwen_tiebreaker_validate($workunit, $results, $plan_class, $assignments = 0) {
    if (!in_array($plan_class, TIEBREAKER_QWEN_CLASSES, true)) {
        throw new RuntimeException("Tiebreaker is for intel_vulkan_8b, nvidia_vulkan_8b, or shared_8b only");
    }
    $unsent = 0;
    $inconclusive = 0;
    foreach ($results as $result) {
        if (intval($result->server_state) === 2 && intval($result->sent_time) === 0
            && intval($result->outcome) === 0 && intval($result->validate_state) === 0) {
            $unsent++;
        } elseif (intval($result->server_state) === 5 && intval($result->outcome) === 1
            && intval($result->validate_state) === 4) {
            $inconclusive++;
        } else {
            throw new RuntimeException("Tiebreaker requires every reported result to be a successful inconclusive");
        }
    }
    // Batch 9 is capped full-resolution 8B work (#2168), the same unit shape as batch 8.
    if (!in_array(intval($workunit->batch), [8, 9], true) || intval($workunit->rsc_disk_bound) !== 19327352832
        || intval($workunit->min_quorum) !== 2 || intval($workunit->target_nresults) !== count($results)
        || intval($workunit->canonical_resultid) !== 0 || intval($workunit->error_mask) !== 0
        || intval($workunit->transitioner_flags ?? -1) !== 0 || intval($workunit->need_validate ?? -1) !== 0
        || intval($workunit->app_version_num ?? -1) !== 0 || intval($assignments) !== 0
        || $unsent !== 1 || $inconclusive < 2) {
        throw new RuntimeException("Tiebreaker requires one unassigned native 8b quorum-2 workunit with "
            ."one unsent replica and only inconclusive successes");
    }
}

// The selected class's batch range in the live plan policy (#2168, #2173): a window may only admit
// a workunit the class can be sent. Intel, AMD and Apple keep max_batch 8 until each one's 1.21
// qualifies, so a batch-9 workunit is refused for them even though the 8B shape matches.
function native_qwen_class_batches($xml, $plan_class) {
    $doc = new DOMDocument();
    if (!@$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Cannot parse plan XML");
    foreach ($doc->getElementsByTagName("plan_class") as $node) {
        $name = $node->getElementsByTagName("name")->item(0);
        if (!$name || trim($name->textContent) !== $plan_class) continue;
        $lo = $node->getElementsByTagName("min_batch")->item(0);
        $hi = $node->getElementsByTagName("max_batch")->item(0);
        if (!$lo || !$hi || !ctype_digit(trim($lo->textContent)) || !ctype_digit(trim($hi->textContent))) {
            throw new RuntimeException("$plan_class has no batch bounds in the live plan policy");
        }
        return [intval(trim($lo->textContent)), intval(trim($hi->textContent))];
    }
    throw new RuntimeException("$plan_class is not in the live plan policy");
}

// Refuses a workunit outside the live batch range of every class the window opens (shared_8b
// opens Intel and NVIDIA together).
function native_qwen_live_batch_validate($xml, $plan_class, $batch) {
    $classes = $plan_class === "shared_8b" ? ["intel_vulkan_8b", "nvidia_vulkan_8b"] : [$plan_class];
    foreach ($classes as $class) {
        [$lo, $hi] = native_qwen_class_batches($xml, $class);
        if (intval($batch) < $lo || intval($batch) > $hi) {
            throw new RuntimeException("Workunit batch ".intval($batch)." is outside $class's live batches $lo..$hi");
        }
    }
}

// BOINC enables <one_result_per_host_per_wu> only as a self-closing flag or a numeric true
// value; empty pairs, CDATA and nested markup leave it off, so accept only <tag/> or <tag>1</tag>.
function native_qwen_one_result_per_host($path) {
    $reader = new XMLReader();
    if (!$reader->open($path, null, LIBXML_NONET)) return false;
    $enabled = 0;
    $found = 0;
    $stack = [];
    while (@$reader->read()) {
        if ($reader->nodeType === XMLReader::END_ELEMENT) {
            array_pop($stack);
        } elseif ($reader->nodeType === XMLReader::ELEMENT) {
            $here = array_merge($stack, [$reader->name]);
            if ($reader->name === "one_result_per_host_per_wu") {
                $found++;
                if ($here === ["boinc", "config", "one_result_per_host_per_wu"]) {
                    if ($reader->isEmptyElement) {
                        $enabled++;
                    } else {
                        $inner = $reader->readInnerXml();
                        if (preg_match('/^\s*1\s*$/D', $inner)) $enabled++;
                    }
                }
            }
            if (!$reader->isEmptyElement) $stack = $here;
        }
    }
    $reader->close();
    // BOINC reads the raw token in the first <config> block, without entity expansion.
    $raw = file_get_contents($path);
    return $found === 1 && $enabled === 1 && $raw !== false
        && preg_match_all('/<one_result_per_host_per_wu[\s>\/]/', $raw) === 1
        && preg_match_all('/<config[\s>\/]/', $raw) === 1
        && preg_match('/<config>(?:(?!<\/config>).)*(?:<one_result_per_host_per_wu\s*\/>|'
            .'<one_result_per_host_per_wu>\s*1\s*<\/one_result_per_host_per_wu>)/s', $raw) === 1;
}

function native_qwen_cohort_validate($workunit, $results, $plan_class, $ordinary_canary = false, $assignments = 0) {
    if (!in_array($plan_class, NATIVE_QWEN_CLASSES, true)) {
        throw new RuntimeException("Unsupported native class");
    }
    if ($ordinary_canary && $plan_class !== "amd_vulkan_8b") {
        throw new RuntimeException("Ordinary canary is for amd_vulkan_8b only");
    }
    $xiaomi = in_array($plan_class, NATIVE_XIAOMI_CLASSES, true);
    $model = in_array($plan_class, NATIVE_QWEN_2B_CLASSES, true) ? "2b" : "8b";
    // Batch 9 is capped full-resolution 8B work (#2168): every 8B class takes it but
    // nvidia_vulkan_6gb_8b, whose plan class keeps max_batch 8, so a 6 GB card stays on half res.
    $batches = $xiaomi ? [$plan_class === "mt_x08" ? 110 : 108] : ($model === "2b" ? [2]
        : ($plan_class === "nvidia_vulkan_6gb_8b" ? [8] : [8, 9]));
    // The 0.8B model's units carry the same disk bound as the 2B's (Target::disk_bound in usnm-boinc).
    $disk = $xiaomi || $model === "2b" ? 12884901888 : 19327352832;
    $targeted = !$ordinary_canary && in_array($plan_class, TARGETED_QWEN_CLASSES, true)
        && ($plan_class === "amd_vulkan_8b" || count($results) === 0);
    if (!in_array(intval($workunit->batch), $batches, true) || intval($workunit->rsc_disk_bound) !== $disk
        || intval($workunit->min_quorum) !== 2 || intval($workunit->target_nresults) !== 2
        || intval($workunit->canonical_resultid) !== 0 || intval($workunit->error_mask) !== 0
        || ($ordinary_canary && (count($results) !== 2 || intval($assignments) !== 0
            || intval($workunit->transitioner_flags ?? -1) !== 0
            || intval($workunit->need_validate ?? -1) !== 0
            || intval($workunit->app_version_num ?? -1) !== 0))
        || (!$ordinary_canary && ($targeted ? (
            count($results) !== 0 || intval($workunit->transitioner_flags ?? 0) !== 2
            || intval($workunit->transition_time ?? 0) <= time()
            || intval($workunit->need_validate ?? 0) !== 0
            // A pin keeps the test hosts' replicas on the version under test (native_qwen_pin_validate).
            || ($plan_class === "nvidia_cuda_8b" && intval($workunit->app_version_num ?? 0) <= 0)
        ) : count($results) !== 2))) {
        throw new RuntimeException($ordinary_canary
            ? "AMD ordinary canary requires one unassigned, unbound quorum-2 workunit with two unsent replicas"
            : "Expected unaccepted native quorum-2 work: two unsent results, or targeted staging without results (AMD takes only that)");
    }
    foreach ($results as $result) {
        if (intval($result->server_state) !== 2 || intval($result->sent_time) !== 0) {
            throw new RuntimeException("Enable requires two unsent results; use --stop to close any campaign");
        }
    }
}

// A targeted CUDA unit is pinned to a version number that only the CUDA class has among the loaded
// versions: with another class on that number, a test host could read it through that class. The
// feeder loads, for each platform and class, the rows not held: every number from the app's
// min_version up, or only the newest when min_version is 0 (app-version-hold.php's loaded()).
function native_qwen_pin_validate($workunit, $versions, $plan_class, $min_version) {
    $pin = intval($workunit->app_version_num ?? 0);
    $min_version = intval($min_version);
    $groups = [];
    foreach ($versions as $version) {
        if (intval($version->deprecated) !== 0) continue;
        $groups[$version->plan_class][intval($version->platformid)][] = intval($version->version_num);
    }
    $classes = [];
    foreach ($groups as $class => $platforms) {
        foreach ($platforms as $numbers) {
            if (in_array($pin, $numbers, true) && $pin >= ($min_version ?: max($numbers))) $classes[$class] = true;
        }
    }
    if ($pin <= 0 || array_keys($classes) !== [$plan_class]) {
        throw new RuntimeException("Targeted staging needs app_version_num set to a loaded version that only $plan_class has");
    }
}

function native_qwen_reservation_guard($original, $updated) {
    $doc = new DOMDocument();
    if (!$doc->loadXML($original, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $xpath = new DOMXPath($doc);
    $markers = $xpath->query("//comment()[contains(.,'usnm-amd-first-reservation-v1')]");
    if ($markers->length === 0) return;
    if ($markers->length !== 1 || $markers->item(0)->parentNode !== $doc->documentElement
        || !preg_match('/^usnm-amd-first-reservation-v1:[a-f0-9]{32}:([1-9][0-9]*):[1-9][0-9]*$/D',
            trim($markers->item(0)->nodeValue), $match)) {
        throw new RuntimeException("Invalid AMD-first reservation marker");
    }
    $reserved = intval($match[1]);
    $after = new DOMDocument();
    if (!$after->loadXML($updated, LIBXML_NONET)) throw new RuntimeException("Invalid updated plan XML");
    $new = new DOMXPath($after);
    foreach (array_merge(NATIVE_QWEN_CLASSES, ["docker_nvidia_cuda_8b"]) as $name) {
        $node = $new->query("//plan_class[name='$name']")->item(0);
        // A policy from before the Xiaomi classes (#1776) has none of them; that is not a lease problem.
        // They take batches 108 and 110 only, so no range of theirs competes for the reserved batch-8 unit.
        if (in_array($name, NATIVE_XIAOMI_CLASSES, true)) continue;
        $low = $node ? $new->query("min_wu_id", $node) : null;
        $high = $node ? $new->query("max_wu_id", $node) : null;
        if (!$low || $low->length !== 1 || $high->length !== 1
            || !ctype_digit($low->item(0)->nodeValue) || !ctype_digit($high->item(0)->nodeValue)) {
            throw new RuntimeException("AMD-first lease requires bounded native classes");
        }
        $a = intval($low->item(0)->nodeValue);
        $b = intval($high->item(0)->nodeValue);
        $allowed = $name === "amd_vulkan_8b"
            ? (($a === 2 && $b === 1) || ($a === $reserved && $b === $reserved))
            : (($a === 2 && $b === 1) || (2 <= $a && $a <= $b && $b - $a < 10
                && !($a <= $reserved && $reserved <= $b)));
        if (!$allowed) throw new RuntimeException("Release the AMD-first lease before opening competing work");
    }
}

function native_qwen_fresh_pair_validate($workunit, $results, $assignments) {
    native_qwen_cohort_validate($workunit, $results, "nvidia_vulkan_8b");
    if (intval($workunit->appid) !== 6 || intval($assignments) !== 0
        || intval($workunit->transitioner_flags ?? -1) !== 0
        || intval($workunit->need_validate ?? -1) !== 0
        || intval($workunit->app_version_num ?? -1) !== 0
        || intval($workunit->hr_class ?? -1) !== 0) {
        throw new RuntimeException("Fresh pair requires ordinary unassigned native work");
    }
    foreach ($results as $result) {
        foreach (["hostid", "outcome", "validate_state", "app_version_id", "received_time"] as $field) {
            if (intval($result->$field ?? -1) !== 0) throw new RuntimeException("Fresh pair is no longer pristine");
        }
    }
}

function native_qwen_fresh_pair_lock($db) {
    // The policy flock does not exclude BOINC's SQL writers. READ table locks
    // protect the final snapshot through rename for both InnoDB and MyISAM.
    if (!$db->do_query("SET SESSION lock_wait_timeout=5")
        || !$db->do_query("LOCK TABLES DBNAME.app READ, DBNAME.workunit READ, DBNAME.result READ, DBNAME.assignment READ")) {
        throw new RuntimeException("Cannot lock fresh-pair database state");
    }
    return function() use ($db) {
        if (!$db->do_query("UNLOCK TABLES")) throw new RuntimeException("Cannot release fresh-pair database lock");
    };
}

// The workunit names of the submitted units of `$roots` under `$share/qwen`, each to its root.
// A production root needs `$production` and a study root `$study`; any other name is refused.
function native_qwen_x08_jobs($share, $roots, $production, $study) {
    if (!$roots) throw new RuntimeException("--plan-class x08 and x08-cpu need at least one --root");
    $names = [];
    foreach ($roots as $root) {
        if (preg_match(X08_PRODUCTION_ROOT, $root)) {
            if (!$production) {
                throw new RuntimeException("Production root $root needs --production, which stays off until the benchmark replicate is scored");
            }
        } elseif (preg_match(X08_STUDY_ROOT, $root)) {
            if (!$study) throw new RuntimeException("Study root $root needs --study");
        } elseif (!preg_match(X08_BENCHMARK_ROOT, $root)) {
            throw new RuntimeException("$root is not a Xiaomi-OCR-0 benchmark (bench-968-x08-*), study (*-x08) or production (x08-*) root");
        }
        $dir = "$share/qwen/$root";
        if (is_link($dir) || !is_dir("$dir/units")) throw new RuntimeException("Missing root $dir");
        foreach (glob("$dir/units/*/qwen.json") ?: [] as $path) {
            $marker = dirname($path)."/submitted";
            if (!is_file($marker)) continue;
            $job = json_decode(file_get_contents($path), true, 512, JSON_THROW_ON_ERROR);
            if (!preg_match('/^[a-f0-9]{64}$/D', $job["id"] ?? "") || ($job["model"] ?? null) !== "xiaomi-ocr-0-q8"
                || ($job["prompt_version"] ?? null) !== 5) {
                throw new RuntimeException("$path is not a Xiaomi-OCR-0 request-version-5 job");
            }
            // The marker holds the workunit name submit gave create_work; a job that no longer
            // matches it is no evidence of what the root submitted.
            $name = "usnm_qwen_".$job["id"];
            if (file_get_contents($marker) !== $name) {
                throw new RuntimeException("$marker does not name $name");
            }
            $names[$name] = $root;
        }
    }
    if (!$names) throw new RuntimeException("The named roots have no submitted units");
    return $names;
}

// [first, last] workunit id of `$owned` (the roots' workunits), after checking each is a
// quorum-2 Xiaomi-OCR-0 workunit and that `$inside` (every batch-108 Qwen workunit from first to
// last) holds no workunit of another root.
function native_qwen_x08_range($owned, $inside, $names, $batch = 108) {
    $ids = [];
    foreach ($owned as $wu) {
        if (!isset($names[$wu->name]) || intval($wu->batch) !== $batch || intval($wu->min_quorum) !== 2
            || intval($wu->target_nresults) !== 2 || intval($wu->rsc_disk_bound) !== X08_DISK_BOUND) {
            throw new RuntimeException("Workunit {$wu->id} is not a quorum-2 batch-$batch Xiaomi-OCR-0 unit of the named roots");
        }
        $ids[] = intval($wu->id);
    }
    if (count($ids) !== count($names)) throw new RuntimeException("A submitted unit of the named roots has no workunit");
    $first = min($ids);
    $last = max($ids);
    if ($first <= 1) throw new RuntimeException("Unexpected workunit id");
    foreach ($inside as $wu) {
        if (intval($wu->id) >= $first && intval($wu->id) <= $last && !isset($names[$wu->name])) {
            throw new RuntimeException("Batch-$batch workunit {$wu->id} ({$wu->name}) lies inside the range and is not from a named root");
        }
    }
    return [$first, $last];
}

// All five Xiaomi-OCR-0 classes bounded to [$low, $high]; [2, 1] closes them.
function native_qwen_x08_xml($xml, $low, $high, $group = "x08") {
    if (!(($low === 2 && $high === 1) || (2 <= $low && $low <= $high))) {
        throw new RuntimeException("Invalid x08 range");
    }
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $xpath = new DOMXPath($doc);
    foreach (X08_GROUPS[$group]["classes"] as $name) {
        $nodes = $xpath->query("//plan_class[name='$name']");
        if ($nodes->length !== 1) throw new RuntimeException("Missing or duplicate $name class");
        $node = $nodes->item(0);
        if ($xpath->query("project_prefs_tag", $node)->length) throw new RuntimeException("Unexpected $name account gate");
        foreach (["min_wu_id" => $low, "max_wu_id" => $high] as $tag => $value) {
            $fields = $xpath->query($tag, $node);
            if ($fields->length !== 1) throw new RuntimeException("Missing bounded cohort field");
            $fields->item(0)->nodeValue = $value;
        }
    }
    return $doc->saveXML();
}

function native_qwen_cohort_write($project, $plan_class, $workunit_id, $apply, $last_id = null, $general = false,
        $ordinary_canary = false, $tiebreaker = false, $expected_sha256 = null, $revalidate = null,
        $admit_until = null, $keep_general = false, $publication_guard = null, $stranded = null) {
    if ($keep_general && ($general || $ordinary_canary || $tiebreaker || $workunit_id !== 0)) {
        throw new RuntimeException("--keep-general only qualifies --stop");
    }
    if ($tiebreaker && (!in_array($plan_class, TIEBREAKER_QWEN_CLASSES, true) || $general || $ordinary_canary
            || $workunit_id <= 1 || ($last_id !== null && $last_id !== $workunit_id))) {
        throw new RuntimeException("Tiebreaker is one intel_vulkan_8b, nvidia_vulkan_8b, or shared_8b workunit");
    }
    if ($ordinary_canary && ($plan_class !== "amd_vulkan_8b" || $general || $workunit_id <= 1
            || ($last_id !== null && $last_id !== $workunit_id))) {
        throw new RuntimeException("Ordinary canary is one amd_vulkan_8b workunit");
    }
    if ($general && (!isset(GENERAL_MARKERS[$plan_class]) || $workunit_id !== 0 || ($last_id !== null && $last_id !== 0))) {
        throw new RuntimeException("General admission is for ".implode(" and ", array_keys(GENERAL_MARKERS))." only and has no workunit identity");
    }
    $path = "$project/plan_class_spec.xml";
    if (is_link($path)) throw new RuntimeException("Refusing symlinked plan XML");
    $lock_path = "$project/.native-qwen-cohort.lock";
    if (is_link($lock_path)) throw new RuntimeException("Refusing symlinked cohort lock");
    // Before the policy lock: it may take STRANDED_GATE_SECONDS.
    $stranded_report = $stranded === null ? null : $stranded($apply);
    $lock = fopen($lock_path, "c");
    if (!$lock || !flock($lock, LOCK_EX)) throw new RuntimeException("Cannot lock cohort policy");
    $staged = null;
    $unlock_database = null;
    try {
        $original = file_get_contents($path);
        if ($original === false) throw new RuntimeException("Cannot read plan XML");
        if ($expected_sha256 !== null && (!preg_match('/^[a-f0-9]{64}$/D', $expected_sha256)
            || hash("sha256", $original) !== $expected_sha256)) {
            throw new RuntimeException("Policy changed since reviewed preview");
        }
        if ($publication_guard !== null) $unlock_database = $publication_guard();
        // Under the policy lock, with the policy text this write changes (#2173); the x08 callback
        // takes no argument and ignores it.
        if ($revalidate !== null) $revalidate($original);
        if ($general && $plan_class === "nvidia_vulkan_6gb_8b") native_qwen_gpu_ram_cap_guard($project, $original);
        // Lock waits/DB revalidation can cross an automatic admission deadline; closing stays allowed.
        $admission_expired = function() use ($admit_until, $workunit_id) {
            if ($admit_until !== null && $workunit_id > 1 && time() >= $admit_until) {
                throw new RuntimeException("Admission deadline passed under the policy lock");
            }
        };
        $admission_expired();
        $updated = isset(X08_GROUPS[$plan_class])
            ? native_qwen_x08_xml($original, $workunit_id > 1 ? $workunit_id : 2, $workunit_id > 1 ? $last_id : 1, $plan_class)
            : ($general ? native_qwen_general_xml($original, $plan_class)
                : native_qwen_cohort_xml($original, $plan_class, $workunit_id, $last_id, $keep_general));
        native_qwen_reservation_guard($original, $updated);
        $proof = [
            "plan_class" => $plan_class, "workunit_id" => $workunit_id,
            "last_workunit_id" => $last_id ?? $workunit_id,
            "other_managed_class_closed" => isset(X08_GROUPS[$plan_class])
                || (!$general && native_qwen_other_closed($updated, $plan_class)),
            "admission_mode" => $general ? "general"
                : ($workunit_id > 1 ? ($ordinary_canary ? "ordinary_canary" : ($tiebreaker ? "tiebreaker" : "bounded")) : "closed"),
            "independent_amd_window" => true, "general_admission" => native_qwen_general_admitted($updated),
            "apply" => $apply,
            "before_sha256" => hash("sha256", $original),
            "after_sha256" => hash("sha256", $updated),
        ];
        if ($unlock_database !== null) $proof["fresh_pair_guard"] = "mysql-read-lock-v1";
        if ($stranded_report !== null) {
            $proof["stranded_unsent_workunits"] = $stranded_report($original, $updated, $apply && $original !== $updated);
        }
        if ($apply && $original !== $updated) {
            $journal = "$project/ops-issue-559/native-cohort";
            if (is_link("$project/ops-issue-559") || is_link($journal)) {
                throw new RuntimeException("Refusing symlinked journal directory");
            }
            if (!is_dir($journal) && !mkdir($journal, 0700, true)) throw new RuntimeException("Cannot create journal");
            [$intent, $earlier] = native_qwen_general_intent($journal, $original, $updated);
            $id = bin2hex(random_bytes(16));
            $record = fopen("$journal/$id.json", "x");
            if (!$record) throw new RuntimeException("Cannot create journal");
            $bytes = json_encode($proof + ["general_intent" => $intent, "original_xml" => $original], JSON_PRETTY_PRINT)."\n";
            if (fwrite($record, $bytes) !== strlen($bytes) || !fflush($record) || !fsync($record)) {
                fclose($record);
                throw new RuntimeException("Cannot persist original policy");
            }
            fclose($record);
            // Readers take the newest record by modification time, and this function reads it
            // in whole seconds: keep each record strictly newer than the one before it.
            clearstatcache();
            if ($earlier !== null && filemtime("$journal/$id.json") <= $earlier
                && !touch("$journal/$id.json", $earlier + 1)) {
                throw new RuntimeException("Cannot order journal");
            }
            $staged = "$project/.native-qwen-cohort-$id";
            $stream = fopen($staged, "x");
            if (!$stream) throw new RuntimeException("Cannot stage cohort policy");
            if (fwrite($stream, $updated) !== strlen($updated) || !fflush($stream) || !fsync($stream)) {
                fclose($stream);
                throw new RuntimeException("Cannot persist cohort policy");
            }
            fclose($stream);
            if (!chmod($staged, fileperms($path) & 0777)) throw new RuntimeException("Cannot preserve plan permissions");
            if (hash_file("sha256", $path) !== $proof["before_sha256"]) throw new RuntimeException("Concurrent plan change");
            // Detect a lost DB session after filesystem I/O before exposing its policy.
            if ($revalidate !== null) $revalidate($original);
            $admission_expired();
            if (!rename($staged, $path)) throw new RuntimeException("Cannot replace cohort policy");
            $staged = null;
            if (hash_file("sha256", $path) !== $proof["after_sha256"]) throw new RuntimeException("Policy readback mismatch");
            $proof["journal"] = "$journal/$id.json";
        }
        return $proof;
    } finally {
        try {
            if ($staged !== null) unlink($staged);
        } finally {
            try {
                if ($unlock_database !== null) $unlock_database();
            } finally {
                flock($lock, LOCK_UN);
                fclose($lock);
            }
        }
    }
}

// The child's half of native_qwen_unsent_inventory: the live Qwen versions and the unsent,
// unassigned workunits, as JSON. With $after, only the units with a result newer than that id.
function native_qwen_unsent_read($db_project, $seconds, $after = 0) {
    chdir("$db_project/html/inc");
    require_once("boinc_db.inc");
    $db = BoincDb::get();
    $rows = function($sql) use ($db) {
        $result = $db->do_query($sql);
        if (!is_object($result)) throw new RuntimeException("Unsent work read failed");
        $out = [];
        while ($row = $result->fetch_assoc()) $out[] = $row;
        return $out;
    };
    $limit = max(1, $seconds - 1) * 1000;
    // Taken first: a result made during the reads below is then newer than this.
    $last = $rows("SELECT /*+ MAX_EXECUTION_TIME($limit) */ MAX(id) AS last FROM DBNAME.result");
    $versions = $rows("SELECT /*+ MAX_EXECUTION_TIME($limit) */ av.version_num,av.plan_class,av.platformid,a.min_version"
        ." FROM DBNAME.app_version av JOIN DBNAME.app a ON a.id=av.appid JOIN DBNAME.platform p ON p.id=av.platformid"
        // As the feeder loads them: a deprecated app or platform offers none of its versions.
        ." WHERE av.deprecated=0 AND a.deprecated=0 AND p.deprecated=0 AND a.name='usnm_qwen'");
    // feed_collect.py's reading of unsent work, without the assigned (targeted) workunits.
    $units = $rows("SELECT /*+ MAX_EXECUTION_TIME($limit) */ w.id,w.batch,w.app_version_num,COUNT(*) AS unsent"
        ." FROM DBNAME.workunit w JOIN DBNAME.app a ON a.id=w.appid JOIN DBNAME.result r ON r.workunitid=w.id"
        ." LEFT JOIN (SELECT DISTINCT workunitid FROM DBNAME.assignment) x ON x.workunitid=w.id"
        ." WHERE a.name='usnm_qwen' AND r.server_state=2 AND r.hostid=0 AND r.sent_time=0 AND r.outcome=0"
        ." AND w.canonical_resultid=0 AND w.error_mask=0 AND w.batch<>7301 AND x.workunitid IS NULL"
        .($after > 0 ? " AND r.id>$after" : "")
        ." GROUP BY w.id ORDER BY w.id LIMIT ".(STRANDED_UNIT_LIMIT + 1));
    if (count($units) > STRANDED_UNIT_LIMIT) throw new RuntimeException("Too much unsent work");
    return ["versions" => $versions, "units" => $units, "last_result" => intval($last[0]["last"] ?? 0)];
}

// The inventory, or null when it can't be read in $seconds. Never throws.
function native_qwen_unsent_inventory($db_project, $seconds, $after = 0) {
    $process = null;
    $pipes = [];
    try {
        $process = @proc_open([PHP_BINARY, __FILE__, "--unsent-inventory", $seconds, "--unsent-after", $after,
            "--db-project", $db_project],
            [["file", "/dev/null", "r"], ["pipe", "w"], ["file", "/dev/null", "w"]], $pipes);
        if (!is_resource($process)) return null;
        stream_set_blocking($pipes[1], false);
        $deadline = microtime(true) + $seconds;
        $text = "";
        while (!feof($pipes[1])) {
            $left = $deadline - microtime(true);
            if ($left <= 0) return null;
            $ready = [$pipes[1]];
            $none = null;
            if (stream_select($ready, $none, $none, 0, (int)min(200000, $left * 1000000)) === false) return null;
            $text .= stream_get_contents($pipes[1]);
        }
        $found = json_decode($text, true);
        return is_array($found) && is_array($found["versions"] ?? null) && is_array($found["units"] ?? null)
            && is_int($found["last_result"] ?? null) ? $found : null;
    } catch (Throwable $error) {
        return null;
    } finally {
        if (is_resource($pipes[1] ?? null)) fclose($pipes[1]);
        if (is_resource($process)) {
            if (proc_get_status($process)["running"]) proc_terminate($process, 9);
            proc_close($process);
        }
    }
}

// The batches a plan class takes, as [first, last] ranges. A class that sets neither bound follows
// the patched scheduler's own table (patch-server-apple-gpu.py), which never refuses batch 0.
// feed_collect.py's batch_ranges is the same rule; batch-rule-cases.json tests both.
function native_qwen_batch_ranges($name, $docker, $first, $last) {
    if (!$first && !$last) {
        if ($docker) {
            $expected = ["docker_mt_2b" => 12, "docker_nvidia_cuda_8b" => 18, "docker_intel_opencl_4b" => 104][$name] ?? 1;
        } else {
            $expected = str_contains($name, "_8b") ? 8 : (str_contains($name, "_2b") || $name === "mt" ? 2 : 0);
        }
        if ($expected) {
            $ranges = [[0, 0], [$expected, $expected]];
            if ($docker && $name === "docker") $ranges[] = [7301, 7301]; // trial readings
            return $ranges;
        }
    }
    return [[$first, $last ?: PHP_INT_MAX]];
}

// What each loaded Qwen version takes: [plan class, version number, first and last workunit, first
// and last batch], once for each of its batch ranges. The feeder loads every live number from the
// app's min_version up, or only the newest of each platform and class when that is 0.
function native_qwen_version_windows($xml, $versions) {
    $doc = new DOMDocument();
    if (!$doc->loadXML($xml, LIBXML_NONET)) throw new RuntimeException("Invalid plan XML");
    $plans = [];
    foreach ($doc->getElementsByTagName("plan_class") as $node) {
        $name = trim($node->getElementsByTagName("name")->item(0)?->textContent ?? "");
        $bound = fn($tag) => intval(trim($node->getElementsByTagName($tag)->item(0)?->textContent ?? ""));
        $docker = in_array(trim($node->getElementsByTagName("docker")->item(0)?->textContent ?? "0"), ["", "1"], true);
        $plans[$name] ??= [$bound("min_wu_id"), $bound("max_wu_id") ?: PHP_INT_MAX,
            native_qwen_batch_ranges($name, $docker, $bound("min_batch"), $bound("max_batch"))];
    }
    $plans[""] = [0, PHP_INT_MAX, [[0, PHP_INT_MAX]]];
    $newest = [];
    foreach ($versions as $v) {
        $key = $v["platformid"]." ".$v["plan_class"];
        $newest[$key] = max($newest[$key] ?? 0, intval($v["version_num"]));
    }
    $out = [];
    foreach ($versions as $v) {
        $number = intval($v["version_num"]);
        $least = intval($v["min_version"]) ?: $newest[$v["platformid"]." ".$v["plan_class"]];
        if ($number >= $least && isset($plans[$v["plan_class"]])) {
            [$low, $high, $ranges] = $plans[$v["plan_class"]];
            foreach ($ranges as [$first, $last]) {
                $out[$v["plan_class"]." ".$number." ".$first] = [$v["plan_class"], $number, $low, $high, $first, $last];
            }
        }
    }
    return array_values($out);
}

// The unsent workunits that no loaded version takes under $updated and that either one took under
// $original or, when the change opens $opened, one of those classes would take but for its workunit
// range (left below or above the new window).
function native_qwen_stranded($original, $updated, $opened, $inventory) {
    $unknown = ["status" => "unknown", "workunits" => null, "results" => null, "ids" => []];
    if ($inventory === null) return $unknown;
    try {
        $before = native_qwen_version_windows($original, $inventory["versions"]);
        $after = native_qwen_version_windows($updated, $inventory["versions"]);
    } catch (Throwable $error) {
        return $unknown;
    }
    $takes = function($windows, $unit, $in_range = true) {
        foreach ($windows as [, $number, $low, $high, $first, $last]) {
            if (in_array(intval($unit["app_version_num"]), [0, $number], true)
                && $first <= $unit["batch"] && $unit["batch"] <= $last
                && (!$in_range || ($low <= $unit["id"] && $unit["id"] <= $high))) return true;
        }
        return false;
    };
    $scope = array_filter($after, fn($window) => in_array($window[0], $opened, true));
    $ids = [];
    $results = 0;
    foreach ($inventory["units"] as $unit) {
        if ($takes($after, $unit) || (!$takes($before, $unit) && !$takes($scope, $unit, false))) continue;
        $ids[] = intval($unit["id"]);
        $results += intval($unit["unsent"]);
    }
    return ["status" => "ok", "workunits" => count($ids), "results" => $results,
        "ids" => array_slice($ids, 0, STRANDED_IDS)];
}

// native_qwen_cohort_write's $stranded callback for one change: reads the inventory at once, before
// anything is locked, and returns ($original, $updated, $apply) => the report, or refuses. An
// opening's --apply that would go ahead first looks again, under the locks, for a loaded version
// that changed or a retry made since. An --apply in a report-only scope reads nothing.
function native_qwen_stranded_check($db_project, $plan_class, $stop, $accept) {
    return function($applying) use ($db_project, $plan_class, $stop, $accept) {
        $report_only = in_array($plan_class, STRANDED_REPORT_ONLY, true);
        if ($applying && $report_only) {
            return fn() => ["status" => "not_read", "workunits" => null, "results" => null, "ids" => []];
        }
        $gate = !$stop && !$report_only;
        $inventory = native_qwen_unsent_inventory($db_project, $gate ? STRANDED_GATE_SECONDS : STRANDED_READ_SECONDS);
        return function($original, $updated, $apply) use ($db_project, $inventory, $plan_class, $stop, $accept, $gate) {
            $opened = $stop ? [] : (X08_GROUPS[$plan_class]["classes"]
                ?? ($plan_class === "shared_8b" ? SHARED_QWEN_CLASSES : [$plan_class]));
            $report = native_qwen_stranded($original, $updated, $opened, $inventory);
            if (!$apply || !$gate || $accept) return $report;
            if ($report["workunits"] === 0) {
                $since = native_qwen_unsent_inventory($db_project, STRANDED_RECHECK_SECONDS, $inventory["last_result"]);
                if ($since !== null) {
                    $since["units"] = array_column($since["units"], null, "id") + array_column($inventory["units"], null, "id");
                }
                $report = native_qwen_stranded($original, $updated, $opened, $since);
                if ($report["workunits"] === 0) return $report;
            }
            if ($report["status"] !== "ok") {
                throw new RuntimeException("Cannot read the unsent work this change could strand; try again or pass --accept-stranded");
            }
            throw new RuntimeException("{$report["workunits"]} unsent workunits (".implode(", ", array_slice($report["ids"], 0, 5))
                .(count($report["ids"]) > 5 ? ", ..." : "").") would be outside every open class. Name their roots or widen the"
                ." range to keep them, wait for them, or pass --accept-stranded");
        };
    };
}

function native_qwen_x08_main($options, $project, $db_project, $group) {
    $batch = X08_GROUPS[$group]["batch"];
    $stop = array_key_exists("stop", $options);
    $roots = (array)($options["root"] ?? []);
    $production = array_key_exists("production", $options);
    $study = array_key_exists("study", $options);
    $expected_sha256 = $options["expected-policy-sha256"] ?? null;
    foreach (["workunit", "workunit-end", "keep-general", "general", "ordinary-canary", "tiebreaker",
              "fresh-pair", "admit-until"] as $flag) {
        if (array_key_exists($flag, $options)) throw new RuntimeException("--plan-class $group takes --root, not --$flag");
    }
    if (($stop && ($roots || $production || $study)) || (!$stop && !$roots)
        || ($expected_sha256 !== null && !preg_match('/^[a-f0-9]{64}$/D', $expected_sha256))) {
        throw new RuntimeException("usage: --project PATH [--db-project PATH] --plan-class $group (--stop | --root NAME [--root NAME ...] [--production] [--study] [--accept-stranded]) [--expected-policy-sha256 SHA256] [--apply]");
    }
    if ($stop) {
        return native_qwen_cohort_write($project, $group, 0, array_key_exists("apply", $options), 0,
            false, false, false, $expected_sha256, null, null, false, null,
            native_qwen_stranded_check($db_project, $group, true, false));
    }
    // Roots live beside the live project; --db-project is only the database connection.
    $share = dirname($project);
    $names = native_qwen_x08_jobs($share, $roots, $production, $study);
    chdir("$db_project/html/inc");
    require_once("boinc_db.inc");
    $app = BoincApp::lookup("name='usnm_qwen'");
    if (!$app) throw new RuntimeException("Qwen app missing");
    $revalidate = function() use ($app, $names, &$range, $share, $roots, $production, $study, $batch) {
        // A unit submitted since the preview would be left out of the range: rerun instead.
        if (native_qwen_x08_jobs($share, $roots, $production, $study) !== $names) {
            throw new RuntimeException("The named roots' submitted units changed; preview again");
        }
        $owned = [];
        foreach (array_chunk(array_keys($names), 500) as $chunk) {
            $quoted = implode(",", array_map(fn($n) => "'$n'", $chunk));
            $owned = array_merge($owned, BoincWorkunit::enum("appid=".intval($app->id)." AND name IN ($quoted)"));
        }
        $ids = array_map(fn($wu) => intval($wu->id), $owned);
        $inside = $ids ? BoincWorkunit::enum("appid=".intval($app->id)." AND batch=$batch AND id>=".min($ids)
            ." AND id<=".max($ids)) : [];
        $found = native_qwen_x08_range($owned, $inside, $names, $batch);
        if (isset($range) && $found !== $range) throw new RuntimeException("x08 range changed under the policy lock");
        $range = $found;
    };
    $range = null;
    $revalidate();
    $apply = array_key_exists("apply", $options);
    // As for a fresh pair: database read locks hold through the last check and the policy rename,
    // so no workunit can move into this batch inside the range unchecked.
    $proof = native_qwen_cohort_write($project, $group, $range[0], $apply, $range[1],
        false, false, false, $expected_sha256, $revalidate, null, false,
        $apply ? fn() => native_qwen_fresh_pair_lock(BoincDb::get()) : null,
        native_qwen_stranded_check($db_project, $group, false, array_key_exists("accept-stranded", $options)));
    return $proof + ["roots" => array_values(array_unique(array_values($names))), "workunits" => count($names),
        "production" => $production, "study" => $study];
}

function native_qwen_cohort_main() {
    $options = getopt("", ["project:", "db-project:", "plan-class:", "workunit:", "workunit-end:", "stop", "keep-general", "general", "ordinary-canary", "tiebreaker", "apply", "fresh-pair", "expected-policy-sha256:", "admit-until:", "root:", "production", "study", "accept-stranded", "unsent-inventory:", "unsent-after:"]);
    $project = isset($options["project"]) ? realpath($options["project"]) : false;
    $db_project = isset($options["db-project"]) ? realpath($options["db-project"]) : $project;
    if (array_key_exists("unsent-inventory", $options)) {
        if (!$db_project) throw new RuntimeException("--unsent-inventory needs --db-project");
        echo json_encode(native_qwen_unsent_read($db_project, intval($options["unsent-inventory"]),
            intval($options["unsent-after"] ?? 0)), JSON_THROW_ON_ERROR);
        return;
    }
    $plan_class = $options["plan-class"] ?? "nvidia_cuda_2b";
    if (isset(X08_GROUPS[$plan_class])) {
        if (!$project || !is_dir($project) || !$db_project || !is_file("$db_project/config.xml")) {
            throw new RuntimeException("usage: --project PATH [--db-project PATH] --plan-class $plan_class ...");
        }
        echo json_encode(native_qwen_x08_main($options, $project, $db_project, $plan_class), JSON_PRETTY_PRINT)."\n";
        return;
    }
    if (isset($options["root"]) || array_key_exists("production", $options) || array_key_exists("study", $options)) {
        throw new RuntimeException("--root, --production and --study are for --plan-class x08 and x08-cpu only");
    }
    $stop = array_key_exists("stop", $options);
    $keep_general = array_key_exists("keep-general", $options);
    $general = array_key_exists("general", $options);
    $ordinary_canary = array_key_exists("ordinary-canary", $options);
    $tiebreaker = array_key_exists("tiebreaker", $options);
    $fresh_pair = array_key_exists("fresh-pair", $options);
    $apply = array_key_exists("apply", $options);
    $expected_sha256 = $options["expected-policy-sha256"] ?? null;
    $admit_until = $options["admit-until"] ?? null;
    if (!$project || !is_dir($project) || !$db_project || !is_file("$db_project/config.xml")
        || (!in_array($plan_class, NATIVE_QWEN_CLASSES, true) && $plan_class !== "shared_8b")
        || (!$stop && !$general && !preg_match('/^[1-9][0-9]*$/', $options["workunit"] ?? ""))
        || (isset($options["workunit-end"]) && !preg_match('/^[1-9][0-9]*$/', $options["workunit-end"]))
        || ($stop && (isset($options["workunit"]) || isset($options["workunit-end"])))
        || ($keep_general && (!$stop || in_array($plan_class, INDEPENDENT_QWEN_CLASSES, true)))
        || ($general && ($stop || !isset(GENERAL_MARKERS[$plan_class])
            || isset($options["workunit"]) || isset($options["workunit-end"])))
        || ($ordinary_canary && ($stop || $general || $plan_class !== "amd_vulkan_8b"
            || !isset($options["workunit"]) || isset($options["workunit-end"])))
        || ($tiebreaker && ($stop || $general || $ordinary_canary
            || !in_array($plan_class, TIEBREAKER_QWEN_CLASSES, true)
            || !isset($options["workunit"]) || isset($options["workunit-end"])))
        || ($fresh_pair && ($stop || $general || $ordinary_canary || $tiebreaker
            || !in_array($plan_class, array_merge(TIEBREAKER_QWEN_CLASSES, ["nvidia_vulkan_6gb_8b"]), true)))
        // A bounded 6 GB window is a fresh pair with a deadline; --general opens it to all work.
        || (!$stop && !$general && $plan_class === "nvidia_vulkan_6gb_8b" && (!$fresh_pair || $admit_until === null))
        || ($expected_sha256 !== null && !preg_match('/^[a-f0-9]{64}$/D', $expected_sha256))
        || ($admit_until !== null && ($stop || $general || !preg_match('/^[1-9][0-9]*$/D', $admit_until)))) {
        throw new RuntimeException("usage: --project PATH [--db-project PATH] [--stop [--keep-general] | --plan-class ".implode("|", array_keys(GENERAL_MARKERS))." --general | --plan-class amd_vulkan_8b --ordinary-canary --workunit ID | --plan-class intel_vulkan_8b|nvidia_vulkan_8b|shared_8b --tiebreaker --workunit ID | --plan-class ".implode("|", NATIVE_QWEN_CLASSES)."|shared_8b --workunit ID [--workunit-end ID (".implode("|", RANGE_QWEN_CLASSES).")]] [--fresh-pair] [--expected-policy-sha256 SHA256] [--admit-until UNIX] [--accept-stranded] [--apply]");
    }
    $id = ($stop || $general) ? 0 : intval($options["workunit"]);
    $last_id = isset($options["workunit-end"]) ? intval($options["workunit-end"]) : $id;
    if ($last_id < $id || $last_id - $id >= 10
        || (!in_array($plan_class, RANGE_QWEN_CLASSES, true) && $last_id !== $id)) {
        throw new RuntimeException("Only ".implode(" and ", RANGE_QWEN_CLASSES)
            ." support a contiguous range of at most ten workunits");
    }
    $revalidate = null;
    if (!$stop && !$general) {
        if ($id <= 1) throw new RuntimeException("Use a newly staged workunit ID greater than 1");
        if ($tiebreaker || $fresh_pair) {
            // The scheduler reads the live project's config; a private --db-project copy must agree.
            if (!native_qwen_one_result_per_host("$project/config.xml")
                || !native_qwen_one_result_per_host("$db_project/config.xml")) {
                throw new RuntimeException(($tiebreaker ? "Tiebreaker" : "Fresh pair")
                    ." requires one_result_per_host_per_wu");
            }
        }
        chdir("$db_project/html/inc");
        require_once("boinc_db.inc");
        $revalidate = function($locked_xml = null) use ($id, $last_id, $plan_class, $ordinary_canary, $tiebreaker, $fresh_pair, $project) {
          // Before the lock it reads the policy; under it, native_qwen_cohort_write passes the
          // locked text, so the batch check is against the policy the window is written into.
          $plan_xml = $locked_xml ?? file_get_contents("$project/plan_class_spec.xml");
          if ($plan_xml === false) throw new RuntimeException("Cannot read plan XML");
          for ($current = $id; $current <= $last_id; $current++) {
            $wu = BoincWorkunit::lookup_id($current);
            $app = $wu ? BoincApp::lookup_id($wu->appid) : null;
            if (!$wu || !$app || $app->name !== "usnm_qwen") throw new RuntimeException("Not a Qwen workunit");
            native_qwen_live_batch_validate($plan_xml, $plan_class, $wu->batch);
            $results = BoincResult::enum("workunitid=$current");
            if ($fresh_pair) {
                native_qwen_fresh_pair_validate($wu, $results,
                    BoincDb::get()->count("assignment", "workunitid=$current"));
            } elseif ($tiebreaker) {
                native_qwen_tiebreaker_validate($wu, $results, $plan_class,
                    BoincDb::get()->count("assignment", "workunitid=$current"));
            } else {
                native_qwen_cohort_validate($wu, $results,
                    $plan_class === "shared_8b" ? "nvidia_vulkan_8b" : $plan_class, $ordinary_canary,
                    $ordinary_canary ? BoincDb::get()->count("assignment", "workunitid=$current") : 0);
                // Its assignment rows are added after the window opens, so there are none to count
                // yet; without them or results BOINC has nothing of this unit to send.
                if ($plan_class === "nvidia_cuda_8b" && count($results) === 0) {
                    native_qwen_pin_validate($wu,
                        BoincAppVersion::enum("appid=".intval($wu->appid)." AND deprecated=0"),
                        $plan_class, $app->min_version);
                }
            }
          }
        };
        $revalidate();
    }
    echo json_encode(native_qwen_cohort_write(
        $project, $plan_class, $id, $apply, $last_id, $general, $ordinary_canary,
        // Every bounded window re-runs its checks, the live batch range among them, under the
        // policy lock (#2173), not only --fresh-pair.
        $tiebreaker, $expected_sha256, $revalidate,
        $admit_until === null ? null : intval($admit_until), $keep_general,
        $fresh_pair && $apply ? fn() => native_qwen_fresh_pair_lock(BoincDb::get()) : null,
        // General admission only takes bounds away from one class, so it can strand nothing.
        $general ? null : native_qwen_stranded_check($db_project, $plan_class, $stop,
            array_key_exists("accept-stranded", $options))
    ), JSON_PRETTY_PRINT)."\n";
}

if (realpath($_SERVER["SCRIPT_FILENAME"] ?? "") === __FILE__) {
    try {
        umask(0077);
        native_qwen_cohort_main();
    } catch (Throwable $error) {
        fwrite(STDERR, $error->getMessage()."\n");
        exit(1);
    }
}
