Rolling upgrade is an important feature a user may want for a managed
Kubernetes service.

.. note::

    Kubernetes version upgrade is only supported by the Fedora CoreOS and
    the Ubuntu drivers.

A user can run a command as shown below to trigger a rolling upgrade of the
Kubernetes version and of the worker operating system.

.. code-block:: bash

    openstack coe cluster upgrade <cluster ID> <new cluster template ID>

The key parameter in the command is the new cluster template ID. For
Kubernetes version upgrade, a newer version for label `kube_tag` should be
provided. Downgrade is not supported.

Worker image
============

On the Fedora CoreOS and Ubuntu drivers the operating system of the workers is
their image. When the new template carries a different image than the template
the nodegroup is on, every worker of the upgraded nodegroup is rebuilt from it
in place, one node at a time, keeping its name, address and volumes; the root
disk is replaced, so anything stored on it (`emptyDir`, `hostPath`) is lost and
the pods of the node restart. Nodes are not drained first. Workers added later,
for example by the cluster autoscaler, boot the same image. A rebuilt node
boots with the user data it was created with, so that data must still work on
the new image.

An upgrade to a template that kept its image leaves the workers alone, so an
image chosen for a nodegroup survives it. The nodegroup also keeps its image
when the template image uses another disk bus, when one of its servers could
not boot it, or when that could not be checked; the reason is logged by the
conductor and the upgrade goes on. Such a nodegroup is moved afterwards by
choosing the image for it, as below.

Whether a server could boot the image is read from its stored user data, with
Magnum's admin credentials and Nova microversion 2.3; a server whose user data
Nova does not return counts as one that could not. The check is the
`[cluster_heat] verify_boot_config_before_rebuild` option, on by default.

Masters keep their image. On Fedora CoreOS their operating system is updated in
place by Zincati when the `os_autoupgrade_enabled` label is set; Zincati is
always off on workers.

Choosing an image
-----------------

A worker nodegroup can be moved to any public image of the distribution of its
template, without a new template:

.. code-block:: bash

    openstack coe nodegroup update <cluster ID> <nodegroup> \
        replace image_id=<image>

The nodegroup is rebuilt one node at a time, as above. An image change cannot
be combined with a flavor change, a label change or a resize in the same
request. A request
the nodegroup cannot follow (another disk bus, a server that could not boot
the image, a stack from before rolling image changes, a check that could not
run, a nodegroup that is being updated) is refused with the reason and
changes nothing.

A change that failed part way leaves the nodegroup in `UPDATE_FAILED` with
some nodes rebuilt. Asking for the same image again takes the roll up where
it stopped, asking for the previous image takes it back. Until one of the two
is done a resize, a flavor change and a label change of that stack are
refused, the autoscaler's resizes included: any update of the stack would make
Heat rebuild the next node, unchecked. The same requests are refused while the
change is still running; that refusal does not fail the nodegroup, and nothing
of the refused request is kept. An upgrade of the cluster carries the roll on
as well, one node at a time.

Images are compared by their Glance ID, so a name and the ID of one image are
the same choice. Give a new image a new name: one uploaded under the name of
the image a nodegroup runs is not seen as a change.

A new nodegroup takes an image with `--image`, and the default workers of a
new cluster take the one named by the `worker_image_id` label. Masters always
boot the template image.

Disk bus
--------

An image with the properties `hw_disk_bus=scsi` and
`hw_scsi_model=virtio-scsi` attaches volumes over virtio-scsi, which lifts the
virtio-blk ceiling of about 24 volumes per node at a cost in disk throughput.
The bus is fixed when a nodegroup is created: a nodegroup cannot be rebuilt
onto an image of another bus, because its attached volumes would stay on the
old one. Add a nodegroup with such an image instead, or pick it for the default
workers at cluster creation.

Network driver
==============

A cluster runs the network driver of its template unless it carries a
`network_driver` label. Setting that label to `cilium` moves a running flannel
cluster to Cilium:

.. code-block:: bash

    openstack coe cluster update <cluster ID> replace \
        labels=<current labels>,network_driver=cilium

An upgrade to a template whose network driver is `cilium` does the same. The
first master replaces flannel with Cilium and then restarts every pod flannel
had wired, so the workloads of the cluster are interrupted until their pods
are back. The pod address range is kept. Cilium enforces the NetworkPolicy
objects flannel ignored.

Cilium needs Kubernetes 1.30 or newer, named by a `kube_tag` label of the
cluster or its template, and takes over only from flannel on its `vxlan`
backend. A cluster on Cilium stays on it whatever flannel or Cilium template
comes next, is upgraded one Kubernetes minor version at a time, and is
refused a template on any other driver. The label is a cluster label: a
nodegroup update that changes it is refused.

Setting the label to `flannel` moves a cluster on Cilium back the same way,
with the same interruption: the first master removes Cilium, clears what it
left on every node (its devices, BPF programs, iptables chains and CNI
configuration), installs flannel and restarts every pod Cilium had wired.
Flannel enforces no NetworkPolicy: the policies stay but stop holding. A
cluster the first master finds unfit for flannel (the chart repository
unreachable, the registry not serving the flannel image over https) stays on
Cilium the same way.

Magnum stamps every change of driver in the `network_driver_generation`
label. The first master takes only a newer stamp, so a Heat update that
replays an older node definition never moves the cluster back.

The masters accept VXLAN (8472/udp) from any address, as they did for flannel.
Cilium reads the identity of a sender from that traffic, so a NetworkPolicy
does not hold against a host that can reach this port of a master: keep the
masters off floating IPs, or filter the port in front of them, where that
matters.

A label change no stack took (Heat refused it, the cluster could not be
reached) fails the update and leaves the labels as they were, so the same
request can be made again.

A cluster the first master finds unfit for Cilium (flannel on another backend
than `vxlan`, a node on a kernel older than 5.10, the chart repository
unreachable, the registry not serving the Cilium agent or operator image over
https) is left on flannel and its update still
completes. The reason is a warning in
`/var/lib/magnum/reconciler-last-run.json` on that master, and every later
reconcile of it tries the move again. Once flannel is removed, if no Cilium
agent becomes ready within ten minutes the update fails, and the cluster has
no pod network until the `cilium` pods in `kube-system` are fixed or the
label is set back to `flannel`.

The label selects a driver only over a template on `flannel` or `cilium`, and
only with the values `flannel` and `cilium`. Before this release the label
meant nothing, so a `cilium` value a cluster, nodegroup or template already
carries would move that cluster on its next update. Look for such labels
before installing this release and remove them:

.. code-block:: sql

    SELECT 'cluster', uuid, labels FROM cluster
     WHERE labels LIKE '%network_driver%'
    UNION ALL SELECT 'nodegroup', uuid, labels FROM nodegroup
     WHERE labels LIKE '%network_driver%'
    UNION ALL SELECT 'cluster_template', uuid, labels FROM cluster_template
     WHERE labels LIKE '%network_driver%';

The security group rules for Cilium's node health probe (TCP 4240 to the
masters) come with the next update of the cluster stack: an upgrade, or a
resize of a cluster already on a template that has them. Until then
`cilium-health` reports the masters unreachable; traffic is not affected.
